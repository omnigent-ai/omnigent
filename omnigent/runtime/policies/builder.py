"""
``build_policy_engine`` — construct a :class:`PolicyEngine` for a
workflow.

Called at the top of ``_run_agent_loop``. Seeds any
``LabelDef.initial`` values that are not already present in
``conversation_labels`` using an
``INSERT ... ON CONFLICT DO NOTHING`` semantic so that two
concurrent workflows on the same conversation (the v2 case
tracked in POLICIES.md Open Q #6) never clobber each other's
view of a label's first value.

Phase 2 scope: zero-policy and declared-policy paths both work;
concrete Policy subclasses land in Phases 3+, and this builder
will start instantiating them as those phases ship.
"""

from __future__ import annotations

import enum
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC
from functools import partial
from typing import Any, TypeVar

import cachetools

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation
from omnigent.entities import Policy as StoredPolicy
from omnigent.errors import ErrorCode, OmnigentError, restart_on_stale_cursor
from omnigent.harness_aliases import canonicalize_harness
from omnigent.llms.context_window import fetch_model_pricing_with_provider
from omnigent.models.model_override import is_databricks_model_id
from omnigent.policies.base import Policy
from omnigent.policies.builtins.safety import (
    PI_NATIVE_NO_ASK_TOOLS,
    SCHEDULED_TASK_APPROVAL_TOOLS,
    ask_on_scheduled_task_change,
    ask_on_scheduled_task_change_except_reminders,
    check_scheduled_task_change,
    role_automation_review,
    watcher_approval_skip,
)
from omnigent.policies.function import FunctionPolicy, resolve_function_policy
from omnigent.policies.registry import function_policy_handler_allowed
from omnigent.policies.schema import (
    SESSION_COST_ASK_APPROVED_STATE_KEY,
    SESSION_COST_UNPRICED_APPROVED_KEY,
    PolicyEvent,
    PolicyResponse,
)
from omnigent.policies.types import PolicyLLMClient
from omnigent.policy_label_guard import reject_policy_label_writes
from omnigent.runtime.credentials.databricks import resolve_databricks_workspace
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.spec.types import (
    DEFAULT_ASK_TIMEOUT,
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    LabelDef,
    LLMConfig,
    Phase,
    PhaseSelector,
    PolicySpec,
)
from omnigent.stores.conversation_store import (
    SPAWN_TREE_READ_CAP,
    ConversationStore,
    DailyCostState,
    SpawnTreeUsage,
)
from omnigent.stores.policy_store import PolicyStore

_logger = logging.getLogger(__name__)

# Dotted path of the per-user daily cost-budget factory. The engine is
# seeded with the session owner's daily-cost rollup ONLY when a policy
# set includes this handler — otherwise the owner + daily-cost lookups
# are skipped entirely, so sessions/deployments that don't use it pay
# nothing extra per evaluation.
_USER_DAILY_COST_POLICY_PATH = "omnigent.policies.builtins.cost.user_daily_cost_budget"

# Dotted path of the per-user monthly cost-budget factory. The engine is
# seeded with the session owner's monthly-cost rollup ONLY when a policy
# set includes this handler.
# Dotted path of the generic per-user period cost-budget factory.
_USER_PERIOD_COST_POLICY_PATH = "omnigent.policies.builtins.cost.user_period_cost_budget"

# Dotted path of the per-subagent cost-budget factory. The engine is
# seeded with the subtree-scoped usage ONLY when a policy set includes
# this handler — otherwise the subtree usage lookup is skipped.
_SUBAGENT_COST_POLICY_PATH = "omnigent.policies.builtins.cost.subagent_cost_budget"

# Hardcoded policy that always ASKs before sys_add_policy executes.
# Injected unconditionally into every engine so agents cannot add
# policies without user approval.
_ASK_ON_ADD_POLICY_SPEC = FunctionPolicySpec(
    name="__ask_on_add_policy",
    # Its callable allows every event but a tool call.
    on=[PhaseSelector(Phase.TOOL_CALL)],
    function=FunctionRef(
        path="omnigent.policies.builtins.safety.ask_on_add_policy",
        arguments=None,
    ),
)

# Same posture for the scheduled-task tools in SCHEDULED_TASK_APPROVAL_TOOLS, except in a
# session whose harness doesn't ask a person (see _required_approval_specs).
# Listing and deleting tasks stay ungated.
ASK_ON_SCHEDULED_TASK_CHANGE_POLICY = "__ask_on_scheduled_task_change"
_ASK_ON_SCHEDULED_TASK_CHANGE_SPEC = FunctionPolicySpec(
    name=ASK_ON_SCHEDULED_TASK_CHANGE_POLICY,
    # Its callable allows every event but a tool call.
    on=[PhaseSelector(Phase.TOOL_CALL)],
    function=FunctionRef(
        path="omnigent.policies.builtins.safety.ask_on_scheduled_task_change",
        arguments=None,
    ),
)

# Where the session's harness doesn't ask a person: the same malformed changes
# are refused, and most valid ones run without the review.
_CHECK_SCHEDULED_TASK_CHANGE_SPEC = FunctionPolicySpec(
    name="__check_scheduled_task_change",
    # Its callable allows every event but a tool call.
    on=[PhaseSelector(Phase.TOOL_CALL)],
    function=FunctionRef(
        path="omnigent.policies.builtins.safety.check_scheduled_task_change",
        arguments=None,
    ),
)

_CHECK_SCHEDULED_TASK_UPDATES_SPEC = replace(
    _CHECK_SCHEDULED_TASK_CHANGE_SPEC, config={"allow_routine_changes": "true"}
)

_CHECK_SDK_SCHEDULED_TASK_CHANGE_SPEC = replace(
    _CHECK_SCHEDULED_TASK_CHANGE_SPEC, config={"require_sdk_preapproval": "true"}
)

# Native Claude Code and Codex run a valid reminder without the review, like their timers.
_ASK_ON_SCHEDULED_TASK_CHANGE_EXCEPT_REMINDERS_SPEC = FunctionPolicySpec(
    name=ASK_ON_SCHEDULED_TASK_CHANGE_POLICY,
    # Its callable allows every event but a tool call.
    on=[PhaseSelector(Phase.TOOL_CALL)],
    function=FunctionRef(
        path="omnigent.policies.builtins.safety.ask_on_scheduled_task_change_except_reminders",
        arguments=None,
    ),
)
_UNREVIEWED_REMINDER_HARNESSES = frozenset({"claude-native", "codex-native"})

# A Pi session in its ``ask`` mode asks before every Pi tool but a read, on its tool hook.
ASK_BEFORE_PI_CHANGES_POLICY = "__ask_before_pi_changes"
_ASK_BEFORE_PI_CHANGES_SPEC = FunctionPolicySpec(
    name=ASK_BEFORE_PI_CHANGES_POLICY,
    # Its callable allows every event but a tool call.
    on=[PhaseSelector(Phase.TOOL_CALL)],
    function=FunctionRef(
        path="omnigent.policies.builtins.safety.ask_before_pi_changes",
        arguments=None,
    ),
)
# Where the server runs Omnigent's bridged tools, it asks before the ones Pi's hook skips.
ASK_BEFORE_PI_BRIDGED_CHANGES_POLICY = "__ask_before_pi_bridged_changes"
_ASK_BEFORE_PI_BRIDGED_CHANGES_SPEC = FunctionPolicySpec(
    name=ASK_BEFORE_PI_BRIDGED_CHANGES_POLICY,
    # Its callable allows every event but a tool call.
    on=[PhaseSelector(Phase.TOOL_CALL)],
    function=FunctionRef(
        path="omnigent.policies.builtins.safety.ask_before_pi_bridged_changes",
        arguments=None,
    ),
)


# Builtins that never read ``context.usage`` or ``subtree_usage``. An engine holding
# only these skips the spawn-tree load that seeds usage; any other policy may read it.
_USAGE_FREE_POLICY_PATHS = frozenset(
    spec.function.path
    for spec in (
        _ASK_ON_ADD_POLICY_SPEC,
        _ASK_ON_SCHEDULED_TASK_CHANGE_SPEC,
        _CHECK_SCHEDULED_TASK_CHANGE_SPEC,
        _ASK_ON_SCHEDULED_TASK_CHANGE_EXCEPT_REMINDERS_SPEC,
        _ASK_BEFORE_PI_CHANGES_SPEC,
        _ASK_BEFORE_PI_BRIDGED_CHANGES_SPEC,
    )
    if spec.function is not None
) | {"omnigent.policies.builtins.safety.block_skills"}


def pi_ask_path_required_policies(tool_name: str) -> tuple[str, ...]:
    """
    The guards an engine must hold to run *tool_name* on Pi's ask-only path.

    Each call needs the Pi guard, which only a Pi ``ask`` session's engine holds. A
    scheduled-task change also needs the review, which asks before it instead.

    :param tool_name: The namespaced tool name, e.g. ``"sys_watch_set"``.
    :returns: The policy names, each of which the engine must hold.
    """
    if tool_name in SCHEDULED_TASK_APPROVAL_TOOLS:
        return (ASK_BEFORE_PI_BRIDGED_CHANGES_POLICY, ASK_ON_SCHEDULED_TASK_CHANGE_POLICY)
    return (ASK_BEFORE_PI_BRIDGED_CHANGES_POLICY,)


# Appended after the session, agent, and admin policies (see _required_approval_specs).
_REQUIRED_APPROVAL_SPECS: tuple[FunctionPolicySpec, ...] = (
    _ASK_ON_ADD_POLICY_SPEC,
    _ASK_ON_SCHEDULED_TASK_CHANGE_SPEC,
)


def _required_approval_specs(
    conversation: Conversation | None, harness: str | None, *, native_tool_hook: bool = False
) -> tuple[FunctionPolicySpec, ...]:
    """
    The approval guards appended to *conversation*'s engine.

    Adding a policy always asks. A session whose harness doesn't ask a person, in a
    mode that skips approval, in an automatic mode, or in Pi without its ``ask`` mode,
    gets the scheduled-task check instead of the review, so malformed changes are still
    refused. Native Claude Code and Codex sessions otherwise keep the review for
    everything but a reminder. A Pi session in ``ask`` mode also asks, on its native
    tool hook before every tool but a read, and elsewhere before Pi's guarded bridged
    tools: filing on another board, terminal commands and new sessions.

    :param conversation: The refreshed conversation row, or ``None`` when there is none.
    :param harness: The harness the session runs, e.g. ``"claude-native"``.
    :param native_tool_hook: Whether the engine evaluates the native CLI's own tool
        calls, as ``POST /policies/evaluate`` does, not Omnigent's bridged tools.
    :returns: The guard specs, in evaluation order.
    """
    from omnigent.server.scheduled.harness_settings import (
        scheduled_task_review,
        session_asks_before_pi_changes,
    )

    review = scheduled_task_review(conversation, harness) if conversation is not None else "ask"
    if review == "check_sdk_mode":
        specs = (_ASK_ON_ADD_POLICY_SPEC, _CHECK_SDK_SCHEDULED_TASK_CHANGE_SPEC)
    elif review == "check_updates":
        specs = (_ASK_ON_ADD_POLICY_SPEC, _CHECK_SCHEDULED_TASK_UPDATES_SPEC)
    elif review == "check":
        specs = (_ASK_ON_ADD_POLICY_SPEC, _CHECK_SCHEDULED_TASK_CHANGE_SPEC)
    elif canonicalize_harness(harness) in _UNREVIEWED_REMINDER_HARNESSES:
        specs = (_ASK_ON_ADD_POLICY_SPEC, _ASK_ON_SCHEDULED_TASK_CHANGE_EXCEPT_REMINDERS_SPEC)
    else:
        specs = _REQUIRED_APPROVAL_SPECS
    if session_asks_before_pi_changes(conversation, harness):
        if native_tool_hook:
            return (*specs, _ASK_BEFORE_PI_CHANGES_SPEC)
        return (*specs, _ASK_BEFORE_PI_BRIDGED_CHANGES_SPEC)
    return specs


def asks_before_pi_changes(spec: AgentSpec, conversation: Conversation | None) -> bool:
    """
    Whether *conversation* is a Pi session that asks before every Pi tool but a read.

    :param spec: The spec the caller resolved for the session, the root bundle's for
        a sub-agent.
    :param conversation: The conversation row, or ``None`` when there is none.
    :returns: Whether its native tool hook's calls need the ``ask`` guard.
    """
    from omnigent.server.scheduled.harness_settings import session_asks_before_pi_changes

    child_spec = _resolve_sub_agent_spec(spec, conversation)
    return session_asks_before_pi_changes(
        conversation, _session_harness(conversation, child_spec or spec)
    )


def _session_harness(conversation: Conversation | None, spec: AgentSpec) -> str | None:
    """
    The harness *conversation* runs, as the server resolves a native session's.

    A native wrapper's label wins, since a wrapper-only session can keep a non-native
    agent declaration; then the session's harness override, then the agent's executor.

    :param conversation: The refreshed conversation row, or ``None`` when there is none.
    :param spec: The agent spec the session runs, the child's for a sub-agent.
    :returns: The harness, e.g. ``"claude-native"``.
    """
    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label

    if conversation is None:
        return spec.executor.harness_kind
    wrapper = native_coding_agent_for_wrapper_label(conversation.labels.get(WRAPPER_LABEL_KEY))
    if wrapper is not None:
        return wrapper.harness
    return conversation.harness_override or spec.executor.harness_kind


# The policy caches below are pure caches over the DB and are reached from
# ``asyncio.to_thread`` workers, so they reset themselves if the backing
# cache ever raises instead of turning every evaluation into a deny.

# Bounded cache of ``conversation_id -> session owner``. The owner
# (``LEVEL_OWNER`` grantee) is immutable for a session's lifetime, so
# caching it avoids a ``session_permissions`` lookup on every
# per-tool-call engine build. Only non-``None`` owners are cached (a
# session is granted its owner atomically at creation, so ``None`` is a
# transient single-user/pre-grant state, not worth caching).
_SESSION_OWNER_CACHE: WorkspaceScopedCache[str, str] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=4096), reset_on_error=True
)

_POLICY_SPECS_CACHE_TTL_S = 30.0

# Cached policy lists are stored with the ``time.monotonic()`` of the store read,
# so a no-policy answer can say how old it is (see policy_specs_cache_age).
_CachedPolicySpecs = tuple[list[PolicySpec], float]

# TTL cache of the DB-stored default policies, one entry per workspace
# (the wrapper supplies the workspace; the key is a constant). Default
# policies are admin-managed and change infrequently, so a short TTL
# (30 s) avoids one ``list_defaults()`` DB query per tool-call evaluation
# while still propagating changes within half a minute.
_DEFAULT_POLICY_SPECS_KEY = "default_policies"
_DEFAULT_POLICY_SPECS_CACHE: WorkspaceScopedCache[str, _CachedPolicySpecs] = WorkspaceScopedCache(
    lambda: cachetools.TTLCache(maxsize=256, ttl=_POLICY_SPECS_CACHE_TTL_S), reset_on_error=True
)

# TTL+LRU cache of ``conversation_id -> list[PolicySpec]`` for session-scoped
# policies, workspace-namespaced by the wrapper. Mutations call
# invalidate_session_policy_specs_cache for immediate local eviction
# (single-instance or lucky same-replica routing). The TTL (30 s) is the safety
# ceiling for horizontally-scaled deployments where a DELETE/PATCH on one replica
# cannot evict another replica's in-process cache — without it, a deleted session
# policy would remain enforced on other replicas indefinitely (no natural expiry).
# TTLCache subsumes LRU eviction, bounding memory the same way.
_SESSION_POLICY_SPECS_CACHE: WorkspaceScopedCache[str, _CachedPolicySpecs] = WorkspaceScopedCache(
    lambda: cachetools.TTLCache(maxsize=4096, ttl=_POLICY_SPECS_CACHE_TTL_S), reset_on_error=True
)


def _get_cost_policy_oldest_period(specs: list[PolicySpec]) -> str | None:
    """
    Find the oldest period across all cost-budget policies.

    Scans for daily and period cost-budget policies, determines the start
    date for each period, and returns the period string for the oldest one.
    This allows fetching all daily cost records needed by all policies in
    a single query.

    :param specs: The merged policy specs for the engine.
    :returns: The period string ("day", "week", "month", "quarter", "year")
        for the oldest period, or None if no cost-budget policies are present.
    """
    from datetime import datetime, timedelta

    from omnigent.db.utils import now_epoch

    # Collect all periods from cost-budget policies
    periods: list[str] = []

    for s in specs:
        if not isinstance(s, FunctionPolicySpec) or s.function is None:
            continue
        # Legacy daily cost budget policy
        if s.function.path == _USER_DAILY_COST_POLICY_PATH:
            periods.append("day")
        # Generic period policy
        elif s.function.path == _USER_PERIOD_COST_POLICY_PATH:
            args = s.function.arguments or {}
            period = args.get("period")
            if period:
                periods.append(period)

    if not periods:
        return None

    # Calculate start date for each period and find the oldest
    now = now_epoch()
    dt = datetime.fromtimestamp(now, tz=UTC)

    def period_start_date(period: str) -> datetime:
        if period == "day":
            return datetime.combine(dt.date(), datetime.min.time(), tzinfo=UTC)
        if period == "week":
            # ISO week starts on Monday
            start = dt.date() - timedelta(days=dt.weekday())
            return datetime.combine(start, datetime.min.time(), tzinfo=UTC)
        if period == "month":
            return datetime(dt.year, dt.month, 1, tzinfo=UTC)
        if period == "quarter":
            quarter = (dt.month - 1) // 3 + 1
            start_month = (quarter - 1) * 3 + 1
            return datetime(dt.year, start_month, 1, tzinfo=UTC)
        if period == "year":
            return datetime(dt.year, 1, 1, tzinfo=UTC)
        # Unknown period, treat as day
        return datetime.combine(dt.date(), datetime.min.time(), tzinfo=UTC)

    # Find the period with the oldest start date
    return min(periods, key=period_start_date)


def _policies_read_usage(specs: Sequence[PolicySpec]) -> bool:
    """
    Return whether any policy in *specs* may read the usage seeds.

    :param specs: Policy specs the engine would hold.
    :returns: ``False`` only when every spec is a builtin in
        :data:`_USAGE_FREE_POLICY_PATHS`.
    """
    return not all(
        isinstance(s, FunctionPolicySpec)
        and s.function is not None
        and s.function.path in _USAGE_FREE_POLICY_PATHS
        for s in specs
    )


def _needs_subtree_usage(specs: list[PolicySpec]) -> bool:
    """
    Return whether any policy in *specs* is the per-subagent cost-budget.

    Drives the conditional injection: only when this returns ``True``
    does :func:`build_policy_engine` compute the subtree usage seed.

    :param specs: The merged policy specs for the engine.
    :returns: ``True`` when a :class:`FunctionPolicySpec` references the
        ``subagent_cost_budget`` factory.
    """
    return any(
        isinstance(s, FunctionPolicySpec)
        and s.function is not None
        and s.function.path == _SUBAGENT_COST_POLICY_PATH
        for s in specs
    )


def _normalize_usage_for_engine(usage: dict[str, float]) -> dict[str, float]:
    """
    Normalize a usage dict for injection into the policy engine.

    Removes display-only fields (``by_model``) and converts the
    enforcement-cost field (``policy_cost_usd``) to the engine's
    canonical ``total_cost_usd`` key. Both operations are idempotent:
    if a field is absent, the operation is a no-op.

    :param usage: The usage dict to normalize (modified in-place).
    :returns: The normalized dict (same object, for chaining).
    """
    usage.pop("by_model", None)
    policy_cost = usage.pop("policy_cost_usd", None)
    if policy_cost is not None:
        usage["total_cost_usd"] = policy_cost
    return usage


def _resolve_session_owner_cached(
    conversation_id: str,
    conversation_store: ConversationStore,
) -> str | None:
    """
    Resolve a session's owner, caching the immutable result.

    :param conversation_id: The session, e.g. ``"conv_abc123"``.
    :param conversation_store: Store for the owner lookup.
    :returns: The owner user id, or ``None`` when the session has no
        owner grant (single-user mode).
    """
    owner: str | None = _SESSION_OWNER_CACHE.get(conversation_id)
    if owner is not None:
        return owner
    owner = conversation_store.get_session_owner(conversation_id)
    if owner is not None:
        _SESSION_OWNER_CACHE[conversation_id] = owner
    return owner


def _load_user_daily_cost(
    conversation_id: str,
    conversation_store: ConversationStore,
) -> list[DailyCostState]:
    """
    Read the session owner's per-UTC-day cost rollup as the engine seed.

    Returns a single-element list containing today's cost state, formatted
    consistently with period cost loading so both daily and period policies
    can consume the same ``user_daily_cost`` context field.

    :param conversation_id: The session, e.g. ``"conv_abc123"``.
    :param conversation_store: Store for the owner + daily-cost lookups.
    :returns: Single-element list with today's cost state, or empty list
        in single-user mode.
    """
    from omnigent.db.utils import now_epoch, utc_day

    owner = _resolve_session_owner_cached(conversation_id, conversation_store)
    if owner is None:
        return []

    today = utc_day(now_epoch())
    # Use list_daily_cost_states to get today's record in the same format
    # as period budgets, so both can consume the same context field
    return conversation_store.list_daily_cost_states(owner, today)


def _utc_day(epoch: int) -> str:
    """Return the UTC calendar day for an epoch timestamp as ``"YYYY-MM-DD"``.

    :param epoch: Unix epoch seconds.
    :returns: UTC day string, e.g. ``"2026-08-21"``.
    """
    from datetime import datetime

    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d")


def _utc_week(epoch: int) -> str:
    """Return the UTC ISO week for an epoch timestamp as ``"YYYY-Www"``.

    :param epoch: Unix epoch seconds.
    :returns: UTC ISO week string, e.g. ``"2026-W34"``.
    """
    from datetime import datetime

    dt = datetime.fromtimestamp(epoch, tz=UTC)
    year, week, _ = dt.isocalendar()
    return f"{year}-W{week:02d}"


def _utc_month(epoch: int) -> str:
    """Return the UTC calendar month for an epoch timestamp as ``"YYYY-MM"``.

    :param epoch: Unix epoch seconds.
    :returns: UTC month string, e.g. ``"2026-08"``.
    """
    from datetime import datetime

    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m")


def _utc_quarter(epoch: int) -> str:
    """Return the UTC calendar quarter for an epoch timestamp as ``"YYYY-Qq"``.

    :param epoch: Unix epoch seconds.
    :returns: UTC quarter string, e.g. ``"2026-Q3"``.
    """
    from datetime import datetime

    dt = datetime.fromtimestamp(epoch, tz=UTC)
    quarter = (dt.month - 1) // 3 + 1
    return f"{dt.year}-Q{quarter}"


def _utc_year(epoch: int) -> str:
    """Return the UTC calendar year for an epoch timestamp as ``"YYYY"``.

    :param epoch: Unix epoch seconds.
    :returns: UTC year string, e.g. ``"2026"``.
    """
    from datetime import datetime

    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y")


def _load_user_period_cost(
    conversation_id: str,
    conversation_store: ConversationStore,
    period: str,
) -> list[DailyCostState]:
    """
    Read the session owner's daily cost records for the current period.

    Resolves the owner (cached) and queries all daily cost records for the
    current period's date range. Returns a list of daily cost dicts, each
    containing ``{cost_usd, ask_approved_usd, user_id, day_utc}``.
    The policy function aggregates these to compute the period total.

    When the session has no owner grant (single-user mode), returns an
    empty list so the per-user period budget never trips.

    :param conversation_id: The session, e.g. ``"conv_abc123"``.
    :param conversation_store: Store for the owner + daily-cost lookups.
    :param period: Time period granularity: ``"day"``, ``"week"``,
        ``"month"``, ``"quarter"``, or ``"year"``.
    :returns: List of daily cost dicts, one per day in the period. Empty
        in single-user mode.
    """
    from datetime import datetime, timedelta

    from omnigent.db.utils import now_epoch

    owner = _resolve_session_owner_cached(conversation_id, conversation_store)
    if owner is None:
        return []

    # Calculate date range for the period
    now = now_epoch()
    dt = datetime.fromtimestamp(now, tz=UTC)

    if period == "day":
        start = dt.date()
    elif period == "week":
        # ISO week starts on Monday
        start = dt.date() - timedelta(days=dt.weekday())
    elif period == "month":
        start = dt.date().replace(day=1)
    elif period == "quarter":
        quarter = (dt.month - 1) // 3 + 1
        start_month = (quarter - 1) * 3 + 1
        start = dt.date().replace(month=start_month, day=1)
    elif period == "year":
        start = dt.date().replace(month=1, day=1)
    else:
        # Fallback: treat as single day
        start = dt.date()

    start_date = start.isoformat()

    # Query daily cost records for the period
    return conversation_store.list_daily_cost_states(owner, start_date)


class PolicyBuild(enum.Enum):
    """Which engine an evaluation needs, from :func:`policy_build_needed`."""

    #: No policy or guard would fire; the evaluation allows without an engine.
    NONE = "none"
    #: Only mandatory approval guards fire; no spawn tree is needed.
    GUARDS = "guards"
    #: A session, agent or admin policy, or a guarded mutation, needs the full build.
    FULL = "full"


def policy_build_needed(
    *,
    spec: AgentSpec,
    conversation_id: str,
    default_policies: list[PolicySpec] | None,
    policy_store: PolicyStore | None,
    phase: Phase | None = None,
    tool_name: str | None = None,
    conversation: Conversation | None = None,
    native_tool_hook: bool = False,
) -> PolicyBuild:
    """Return which engine this evaluation needs, without building one.

    Used as a fast-path guard in ``POST /policies/evaluate`` to skip the engine
    build (and its conversation-store reads for labels, state, usage and the spawn
    tree) when nothing would fire, and to skip the spawn-tree read when only a Pi
    ``ask`` guard would. Reads from the same caches as :func:`build_policy_engine`,
    so the check is O(1) for warm cache hits.

    :param spec: The agent's parsed spec.
    :param conversation_id: Conversation id, e.g. ``"conv_abc123"``.
    :param default_policies: Server-wide policies from ``RuntimeCaps``.
    :param policy_store: Session-scoped policy store; ``None`` means no DB
        policies are configured.
    :param phase: The evaluation phase, if known.
    :param tool_name: The tool being called (for ``PHASE_TOOL_CALL`` events).
    :param conversation: The conversation row when the caller holds one. For
        sub-agent conversations this lets the check see the CHILD spec's own
        guardrails (which :func:`build_policy_engine` enforces), so a bundle
        whose only policies live on a sub-agent is not fast-path skipped. It
        also names the root whose session policies a sub-agent inherits, so
        pass a row read in the current request.
    :param native_tool_hook: Whether the event is the native CLI's own tool call, as
        on ``POST /policies/evaluate``; a Pi session in ``ask`` mode asks for those.
    :returns: :attr:`PolicyBuild.NONE` when the engine would have no policy that
        fires, :attr:`PolicyBuild.GUARDS` when only the Pi ``ask`` guard would, else
        :attr:`PolicyBuild.FULL`.
    """
    # The engine appends the approval guards (_required_approval_specs), so their
    # TOOL_CALL events must always reach it. Delete needs only live role review
    # unless configured policies require the full engine.
    if phase == Phase.TOOL_CALL and (
        tool_name == "sys_add_policy"
        or (
            tool_name in SCHEDULED_TASK_APPROVAL_TOOLS and tool_name != "sys_scheduled_task_delete"
        )
    ):
        return PolicyBuild.FULL
    if spec.guardrails and spec.guardrails.policies:
        return PolicyBuild.FULL
    child_spec = _resolve_sub_agent_spec(spec, conversation)
    if child_spec is not None and child_spec.guardrails and child_spec.guardrails.policies:
        return PolicyBuild.FULL
    if default_policies:
        return PolicyBuild.FULL
    if _load_default_policy_specs(policy_store):
        return PolicyBuild.FULL
    # Session policies are LRU-cached per (workspace_id, conversation_id) —
    # this is a cache hit on any call after the first for this session.
    if _load_session_policy_specs(conversation_id, policy_store):
        return PolicyBuild.FULL
    # Sub-agents inherit the root session's policies. The row was read in this
    # request and its root never changes, so it names the tree the engine loads.
    if (
        conversation is not None
        and conversation.root_conversation_id != conversation_id
        and _load_session_policy_specs(conversation.root_conversation_id, policy_store)
    ):
        return PolicyBuild.FULL
    if (
        native_tool_hook
        and phase == Phase.TOOL_CALL
        and tool_name not in PI_NATIVE_NO_ASK_TOOLS
        and asks_before_pi_changes(spec, conversation)
    ):
        return PolicyBuild.GUARDS
    return PolicyBuild.NONE


def any_policies_apply(
    *,
    spec: AgentSpec,
    conversation_id: str,
    default_policies: list[PolicySpec] | None,
    policy_store: PolicyStore | None,
    phase: Phase | None = None,
    tool_name: str | None = None,
    conversation: Conversation | None = None,
    native_tool_hook: bool = False,
) -> bool:
    """Return ``True`` when this evaluation may need to run policies.

    Takes the same arguments as :func:`policy_build_needed`.

    :returns: ``False`` when the engine would have an empty policy list and
        ``evaluate()`` would unconditionally return ALLOW/UNSPECIFIED.
    """
    return (
        policy_build_needed(
            spec=spec,
            conversation_id=conversation_id,
            default_policies=default_policies,
            policy_store=policy_store,
            phase=phase,
            tool_name=tool_name,
            conversation=conversation,
            native_tool_hook=native_tool_hook,
        )
        is not PolicyBuild.NONE
    )


def _scheduled_task_policy_fallback(
    policy_spec: PolicySpec,
) -> Callable[[PolicyEvent], PolicyResponse] | None:
    """Resolve the ordinary consent rule shared by full and guard-only engines."""
    if policy_spec is _ASK_ON_SCHEDULED_TASK_CHANGE_SPEC:
        return ask_on_scheduled_task_change
    if policy_spec is _CHECK_SCHEDULED_TASK_CHANGE_SPEC:
        return check_scheduled_task_change
    if policy_spec is _CHECK_SCHEDULED_TASK_UPDATES_SPEC:
        return partial(
            check_scheduled_task_change, config=_CHECK_SCHEDULED_TASK_UPDATES_SPEC.config
        )
    if policy_spec is _CHECK_SDK_SCHEDULED_TASK_CHANGE_SPEC:
        return partial(
            check_scheduled_task_change, config=_CHECK_SDK_SCHEDULED_TASK_CHANGE_SPEC.config
        )
    if policy_spec is _ASK_ON_SCHEDULED_TASK_CHANGE_EXCEPT_REMINDERS_SPEC:
        return ask_on_scheduled_task_change_except_reminders
    return None


# The ask specs a worker's chain may relax for its watches, reminders and task changes.
_WATCHER_SKIP_ELIGIBLE_SPECS: tuple[FunctionPolicySpec, ...] = (
    _ASK_ON_SCHEDULED_TASK_CHANGE_SPEC,
    _ASK_ON_SCHEDULED_TASK_CHANGE_EXCEPT_REMINDERS_SPEC,
)


def _worker_watch_skip_review(
    policy_spec: PolicySpec,
    *,
    conversation: Conversation | None,
    harness: str | None,
    conversation_store: ConversationStore,
    loaded_rows: Mapping[str, Conversation],
) -> Callable[[PolicyEvent], PolicyResponse] | None:
    """The scheduled-task review for a worker's ask spec, relaxed when its chain qualifies.

    Returns ``None`` unless *policy_spec* is an ask spec and *conversation* was started by
    an agent, so no other session reads its chain. The chain is read only when a watch,
    reminder or task change the ask spec would ask about reaches the check.

    :param policy_spec: The guard spec being instantiated.
    :param conversation: The session the policy build loaded, or ``None``.
    :param harness: The harness the conversation runs, e.g. ``"claude-native"``.
    :param conversation_store: The store the chain is read from.
    :param loaded_rows: Rows the build already read for this request, by id, with the watch labels.
    :returns: A policy callable, or ``None`` when the ordinary review applies.
    """
    from omnigent.server.scheduled.harness_settings import (
        started_by_an_agent,
        watcher_approval_skip_allowed,
        worker_scheduled_task_review,
    )

    if conversation is None or not any(
        policy_spec is spec for spec in _WATCHER_SKIP_ELIGIBLE_SPECS
    ):
        return None
    if not started_by_an_agent(conversation):
        return None
    fallback = _scheduled_task_policy_fallback(policy_spec)
    assert fallback is not None
    return watcher_approval_skip(
        fallback,
        partial(
            watcher_approval_skip_allowed,
            conversation.id,
            harness,
            conversation_store,
            loaded_rows,
        ),
        partial(
            worker_scheduled_task_review,
            conversation.id,
            harness,
            conversation_store,
            loaded_rows,
        ),
    )


def build_guard_policy_engine(
    *,
    spec: AgentSpec,
    conversation_id: str,
    conversation_store: ConversationStore,
    expected_agent_id: str | None = None,
    native_tool_hook: bool = False,
    automation_factory: Any = None,
    automation_owner: str | None = None,
) -> PolicyEngine:
    """
    Build an engine holding only the mandatory approval guards.

    No session, agent or admin policy applies, so the engine needs no spawn tree,
    usage or pricing. A fresh conversation selects the guards; eligible Factory
    deletes add only the shared role review's primary-key reads.
    It reads only the labels that pick the guards, the labels a watcher check reads
    from the session, and the turn actor the hook route attributes the call to.

    :param spec: The parsed agent spec, the root bundle's for a sub-agent.
    :param conversation_id: The conversation being evaluated, e.g. ``"conv_abc123"``.
    :param conversation_store: The store the row is read from and the engine writes to.
    :param expected_agent_id: The ``agent_id`` the caller resolved *spec* from; a
        fresh row bound to another agent fails closed, as in :func:`build_policy_engine`.
    :param native_tool_hook: Whether the engine evaluates the native CLI's own tool calls.
    :returns: A :class:`PolicyEngine` with the guards :func:`_required_approval_specs` picks.
    :raises OmnigentError: ``CONFLICT`` when the row is gone or bound to another agent.
    """
    from omnigent.server.agent_session_scope import AUTOMATION_SOURCE_LABEL_KEYS
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.server.scheduled.harness_settings import WATCH_CHAIN_LABEL_KEYS

    conv = conversation_store.get_conversation(
        conversation_id,
        label_keys=tuple(
            dict.fromkeys(
                (
                    _TURN_ACTOR_LABEL,
                    *WATCH_CHAIN_LABEL_KEYS,
                    *(AUTOMATION_SOURCE_LABEL_KEYS if automation_factory is not None else ()),
                )
            )
        ),
    )
    if conv is None:
        raise OmnigentError(
            f"Conversation {conversation_id!r} disappeared while building its "
            f"policy engine; refusing to authorize from a stale snapshot.",
            code=ErrorCode.CONFLICT,
        )
    if expected_agent_id is not None and conv.agent_id != expected_agent_id:
        raise OmnigentError(
            f"Session {conversation_id!r} no longer resolves to agent "
            f"{expected_agent_id!r} (now {conv.agent_id!r}); the spec this "
            f"engine would enforce is stale. Re-resolve and retry.",
            code=ErrorCode.CONFLICT,
        )
    child_spec = _resolve_sub_agent_spec(spec, conv)
    required_specs = _required_approval_specs(
        conv, _session_harness(conv, child_spec or spec), native_tool_hook=native_tool_hook
    )

    def instantiate(policy_spec: FunctionPolicySpec) -> Policy:
        fallback = _scheduled_task_policy_fallback(policy_spec)
        worker_review = _worker_watch_skip_review(
            policy_spec,
            conversation=conv,
            harness=_session_harness(conv, child_spec or spec),
            conversation_store=conversation_store,
            loaded_rows={conv.id: conv},
        )
        if worker_review is not None:
            fallback = worker_review
        if automation_factory is not None and fallback is not None:
            return FunctionPolicy(
                policy_spec,
                role_automation_review(
                    source=conv,
                    spec=child_spec or spec,
                    factory=automation_factory,
                    conversations=conversation_store,
                    owner=automation_owner,
                    fallback=fallback,
                ),
            )
        if worker_review is not None:
            return FunctionPolicy(policy_spec, worker_review)
        return _instantiate_policy(policy_spec, agent_llm=spec.llm, connection_override=None)

    return PolicyEngine(
        policies=[instantiate(s) for s in required_specs],
        label_defs={},
        ask_timeout=_engine_ask_timeout(spec, child_spec),
        conversation_id=conversation_id,
        conversation_title=conv.title,
        initial_labels=dict(conv.labels),
        initial_session_state=dict(conv.session_state),
        conversation_store=conversation_store,
        root_conversation_id=conv.root_conversation_id,
    )


def _engine_ask_timeout(spec: AgentSpec, child_spec: AgentSpec | None) -> int:
    """
    The seconds an engine's ASKs wait for a person.

    A sub-agent's ASKs resolve under its own declared timeout; fall back to the
    root's, then the default.

    :param spec: The spec the caller resolved, the root bundle's for a sub-agent.
    :param child_spec: The sub-agent's own spec, or ``None``.
    :returns: The ASK timeout in seconds.
    """
    if child_spec is not None and child_spec.guardrails is not None:
        return child_spec.guardrails.ask_timeout
    return spec.guardrails.ask_timeout if spec.guardrails else DEFAULT_ASK_TIMEOUT


def _resolve_sub_agent_spec(
    spec: AgentSpec,
    conversation: Conversation | None,
) -> AgentSpec | None:
    """
    Resolve a sub-agent conversation's own child :class:`AgentSpec`.

    Engine-build sites resolve a session's agent binding to the ROOT
    bundle spec, so a sub-agent conversation's engine would otherwise
    hold only the parent's guardrails and silently drop the child's
    (e.g. a stricter ``max_tool_calls_per_session`` on the child).
    This looks up ``conversation.sub_agent_name`` in the root spec's
    ``sub_agents`` tree.

    :param spec: The spec the caller resolved for this session —
        the root bundle spec for sub-agent conversations.
    :param conversation: The conversation row, or ``None`` when the
        caller could not load one.
    :returns: The child :class:`AgentSpec`, or ``None`` when the
        conversation is not a sub-agent or the name does not resolve
        in the tree (native-harness children store a display label
        here).
    """
    if conversation is None or not conversation.sub_agent_name:
        return None
    # Lazy import: workflow imports the policies package at runtime, so a
    # module-level import here would be circular.
    from omnigent.runtime.workflow import _find_spec_by_name

    child_spec = _find_spec_by_name(spec, conversation.sub_agent_name)
    if child_spec is None or child_spec is spec:
        return None
    return child_spec


def build_policy_engine(
    *,
    spec: AgentSpec,
    conversation_id: str,
    conversation_store: ConversationStore,
    conversation: Conversation | None = None,
    expected_agent_id: str | None = None,
    connection_override: dict[str, str] | None = None,
    default_policies: list[PolicySpec] | None = None,
    policy_store: PolicyStore | None = None,
    server_llm: LLMConfig | None = None,
    host_connection: dict[str, str] | None = None,
    native_tool_hook: bool = False,
    automation_factory: Any = None,
    automation_owner: str | None = None,
    automation_task: Any = None,
    automation_project: Any = None,
    automation_delete_review: bool = False,
) -> PolicyEngine:
    """
    Construct the :class:`PolicyEngine` for one workflow.

    When ``spec.guardrails`` is ``None`` (no guardrails
    declared), *default_policies* is empty, and no session
    policies are stored, returns a no-op engine with empty
    policies and labels — the four enforcement sites still
    call through, they just always ALLOW.

    When declared labels have an ``initial`` value and no row
    exists yet in ``conversation_labels``, seeds missing keys via
    :meth:`ConversationStore.set_labels`. The hot cache is built
    from the post-seed snapshot.

    Policy run order: session policies (from the CRUD API)
    first, then agent spec policies, then *default_policies*
    (server-wide admin policies). This lets user-configured
    session policies short-circuit on DENY before agent or
    admin policies run, and gives admin policies the last
    word on ALLOW/ASK decisions.

    For sub-agent conversations, session policies from the
    root (top-level) conversation are inherited and prepended
    before any child-specific session policies. This ensures
    guardrails set on the parent session (e.g. via
    ``sys_add_policy``) also govern spawned sub-agents.
    Structurally identical root and child policies evaluate once
    at the root policy's original position. Same-named policies
    with different handlers or parameters both run, root first,
    so a child cannot shadow or reorder an inherited guardrail.

    :param spec: The parsed agent spec.
    :param conversation_id: The conversation this workflow is
        running on, e.g. ``"conv_abc123"``.
    :param conversation: The already-loaded conversation row for
        ``conversation_id``, when the caller holds a current one — skips
        the builder's own read.

        **Preload contract** (one rule, applied at every preload site):
        a preloaded row may supply only IMMUTABLE identity — its ``id``
        and ``root_conversation_id``. Every mutable field the engine
        depends on (labels, session_state, model_override) is re-derived
        from a fresh read taken here. A row that has since disappeared
        fails closed rather than authorizing from the snapshot. Callers
        that rebuild an engine specifically to observe concurrent writes
        (the native ASK gate's post-lock re-evaluation) pass ``None``.
    :param expected_agent_id: The ``agent_id`` the caller resolved *spec*
        from. ``agent_id`` selects the spec, so it must be read before the
        engine exists and cannot be re-derived here. Passing it lets the builder confirm it against
        the fresh row and fail closed on a mismatch, instead of
        authorizing an evaluation under the previous agent's guardrails.
        ``None`` skips the check (callers with no spec/agent coupling).
    :param conversation_store: The store used for label reads
        and writes. Held by the engine for the life of the
        workflow.
    :param connection_override: Fallback ``{"base_url", "api_key"}``
        used by prompt policies whose spec declares no
        ``llm.connection``. Explicit policy / agent connections
        still win.
    :param default_policies: Server-wide policies appended after
        per-agent policies. Sourced from ``RuntimeCaps.default_policies``
        (parsed from the server ``--config`` YAML at startup).
        ``None`` and ``[]`` both mean no server-wide policies.
    :param policy_store: Session-scoped policy store. When
        provided, enabled policies for ``conversation_id`` are
        loaded and inserted between agent and admin policies in
        the evaluation order.
    :param server_llm: Server-level LLM configuration from
        ``RuntimeCaps.llm``. When provided, a
        :class:`~omnigent.policies.types.PolicyLLMClient` is
        constructed and injected into every function policy's
        ``event["llm_client"]``. ``None`` means no server-level
        LLM — function policies see ``None``.
    :param host_connection: Per-request ``{"base_url", "api_key"}``
        dict resolved from the caller's auth token (e.g. via
        :attr:`RuntimeCaps.policy_llm_connection_factory`). When
        provided, takes precedence over any connection derived from
        ``server_llm.connection`` / ``server_llm.profile``, so LLM
        calls are billed to the request caller rather than a static
        service credential. ``None`` falls back to the server-level
        connection.
    :param native_tool_hook: Whether the engine evaluates the native CLI's own tool
        calls, as ``POST /policies/evaluate`` does; a Pi session in ``ask`` mode then
        asks before every Pi tool but a read, and otherwise before Pi's guarded bridged
        tools (:data:`PI_NATIVE_ASK_BRIDGED_TOOLS`).
    :returns: A :class:`PolicyEngine` ready for evaluation.
    """
    guardrails = spec.guardrails
    agent_policy_specs: list[PolicySpec] = list(guardrails.policies or []) if guardrails else []
    session_policy_specs = _load_session_policy_specs(conversation_id, policy_store)
    if conversation is not None and conversation.id != conversation_id:
        # A misrouted preload would mix one session's labels, state, usage
        # and model into another session's authorization decision — fail
        # closed rather than build an engine from the wrong row.
        raise OmnigentError(
            f"preloaded conversation {conversation.id!r} does not match "
            f"conversation_id {conversation_id!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    conv = (
        conversation
        if conversation is not None
        else conversation_store.get_conversation(conversation_id)
    )
    db_default_policy_specs = _load_default_policy_specs(policy_store)
    admin_policy_specs: list[PolicySpec] = db_default_policy_specs + list(default_policies or [])
    root_policy_specs_by_root: dict[str, list[PolicySpec]] = {}

    def load_root_policy_specs(root: str) -> list[PolicySpec]:
        if root not in root_policy_specs_by_root:
            root_policy_specs_by_root[root] = _load_session_policy_specs(root, policy_store)
        return root_policy_specs_by_root[root]

    def policies_read_usage(row: Conversation) -> bool:
        child = _resolve_sub_agent_spec(spec, row)
        child_specs = list(child.guardrails.policies or []) if child and child.guardrails else []
        inherited = (
            load_root_policy_specs(row.root_conversation_id)
            if row.root_conversation_id != conversation_id
            else []
        )
        specs = session_policy_specs + agent_policy_specs + admin_policy_specs
        return _policies_read_usage(specs + child_specs + inherited)

    # The row in hand only SUGGESTS a tree root. Loading the tree verifies it
    # and reports the root actually used, so everything downstream — the rows,
    # the root's own policies, the accounting sums — comes from one snapshot.
    # Deriving the root from the pre-refresh row while taking rows from a
    # corrected tree was the defect: a conversation deleted and recreated under
    # another root seeded the OLD tree's spend.
    # Full rows only for this conversation and its root (the only rows the
    # engine reads fields from); every other member's place in the tree and usage.
    tree: list[Conversation | SpawnTreeUsage] = []
    root_conversation_id = conversation_id
    tree_paged = False
    tree_skipped = False
    if conv is not None and not policies_read_usage(conv):
        # The tree only seeds usage, so read just this row and its root.
        rows = conversation_store.get_conversations([conversation_id, conv.root_conversation_id])
        fresh_row = rows.get(conversation_id)
        if fresh_row is None or not policies_read_usage(fresh_row):
            root_conversation_id = (fresh_row or conv).root_conversation_id
            tree = [
                rows[row_id]
                for row_id in {conversation_id, root_conversation_id}
                if row_id in rows
            ]
            tree_skipped = True
        else:
            conv = fresh_row
    if conv is not None and not tree_skipped:
        tree, root_conversation_id, tree_paged = _load_verified_tree(
            conversation_id,
            conversation_store,
            conv.root_conversation_id,
            lambda root, store: _load_policy_tree_pages(root, store, conversation_id),
        )
    all_policy_specs = session_policy_specs + agent_policy_specs + admin_policy_specs

    label_defs = dict((guardrails.labels or {}) if guardrails else {})
    # One conversation read (``conv``, resolved above for policy
    # inheritance) and ONE spawn-tree load feed everything below: labels,
    # session state (own + inherited root keys), both usage seeds, and the
    # model override — on the single-page happy path, which is nearly every
    # build; a paged tree pays one further confirming read (see below). The
    # helpers each re-fetched the same rows before — ~4x conversation reads
    # plus two identical tree loads per build, the dominant cost of a
    # policies/evaluate call.
    # Freshness contract, applied to EVERY row this function decides from,
    # regardless of how it arrived: ONLY immutable identity (id,
    # root_conversation_id) survives from the row read above. Every mutable
    # field — labels, session_state, model_override, agent_id — is taken from
    # the tree load, which happened later and is therefore the newest read.
    #
    # The provenance of the earlier row does not change the hazard. A caller's
    # preload and this function's own ``get_conversation`` are both snapshots
    # taken before the tree scan, so both can be stale by the time a decision
    # is made; gating the refresh on ``conversation is not None`` closed the
    # window on one path and left the identical window open on the other.
    #
    # The tree load includes archived rows (archived conversations still hold
    # spend), so a row missing from the tree has genuinely been deleted.
    # Re-read once to confirm, then fail closed — never fall back to the
    # earlier copy, which would authorize from state captured before whatever
    # removed the row.
    if conv is not None:
        fresh_self = next(
            (c for c in tree if c.id == conversation_id and isinstance(c, Conversation)), None
        )
        if fresh_self is None:
            fresh_self = conversation_store.get_conversation(conversation_id)
        if fresh_self is None:
            # The row existed moments ago and is now gone (deleted
            # mid-request). Authorizing from the earlier copy would decide
            # against state that no longer exists; authorizing from empty
            # state would seed a $0 budget and ALLOW. Fail closed.
            raise OmnigentError(
                f"Conversation {conversation_id!r} disappeared while building its "
                f"policy engine; refusing to authorize from a stale snapshot.",
                code=ErrorCode.CONFLICT,
            )
        conv = fresh_self
    # Must run AFTER the refresh: comparing the earlier (stale) row would accept
    # a rebind in the window. Exact equality: a fresh row bound to ``None``, or no
    # fresh row at all, is a mismatch too.
    if expected_agent_id is not None:
        fresh_agent_id = conv.agent_id if conv is not None else None
        if fresh_agent_id != expected_agent_id:
            raise OmnigentError(
                f"Session {conversation_id!r} no longer resolves to agent "
                f"{expected_agent_id!r} (now {fresh_agent_id!r}); the spec this "
                f"engine would enforce is stale. Re-resolve and retry.",
                code=ErrorCode.CONFLICT,
            )
    # A paged tree does not share one read instant: rows on page one were read
    # before page two, so "the tree read is newer than the caller's row" holds
    # for the tree but not for any row inside it. Confirm identity once when
    # that is actually the case — single-page trees, which is nearly all of
    # them, pay nothing.
    if conv is not None and tree_paged:
        confirmed = conversation_store.get_conversation(conversation_id)
        if (
            confirmed is None
            or confirmed.root_conversation_id != root_conversation_id
            or confirmed.agent_id != conv.agent_id
        ):
            raise OmnigentError(
                f"Conversation {conversation_id!r} moved while its spawn tree was "
                f"being paged; refusing to authorize against a tree assembled "
                f"across the change.",
                code=ErrorCode.CONFLICT,
            )
        conv = confirmed
    # A sub-agent conversation runs the CHILD agent's spec, but every
    # engine-build site resolves the session's agent binding to the ROOT
    # bundle spec. Resolve ``conv.sub_agent_name`` to the child spec so the
    # child's own guardrails are enforced too. Resolved from the REFRESHED
    # row (after the tree/identity checks above), per the freshness contract
    # — a delete/recreate race must not enforce a stale child's policies.
    # The child's policies are APPENDED after the parent's and same-name
    # collisions are NOT deduplicated: both instances run, and DENY
    # short-circuit makes the stricter limit the effective one, so a child
    # redeclaring a parent policy name with a looser configuration cannot
    # weaken the parent's fence. Native-harness children whose
    # ``sub_agent_name`` is a display label resolve to no spec and are
    # unaffected.
    child_spec = _resolve_sub_agent_spec(spec, conv)
    # Mandatory approval guards, appended even when no guardrails are declared.
    # Chosen from the refreshed row: the scheduled-task review follows its mode.
    required_specs = _required_approval_specs(
        conv, _session_harness(conv, child_spec or spec), native_tool_hook=native_tool_hook
    )
    all_policy_specs.extend(required_specs)
    child_guardrails = child_spec.guardrails if child_spec is not None else None
    if child_guardrails is not None and child_guardrails.policies:
        agent_policy_specs = agent_policy_specs + list(child_guardrails.policies)
        all_policy_specs = (
            session_policy_specs + agent_policy_specs + admin_policy_specs + list(required_specs)
        )
        if child_guardrails.labels:
            # Child label schemas ADD keys; the parent's schema wins on a
            # collision so a child cannot loosen a parent-declared label
            # constraint.
            label_defs = {**child_guardrails.labels, **label_defs}
    # Session policies are per-conversation, but sub-agents inherit the root
    # conversation's policies so guardrails set on the top-level session (e.g.
    # via sys_add_policy) also govern spawned children. Loaded from the
    # VERIFIED root, after the refresh: reading them from the caller's
    # suggested root inherited another tree's guardrails.
    if root_conversation_id != conversation_id:
        root_policy_specs = load_root_policy_specs(root_conversation_id)
        # Keep the root copy of an exact duplicate so attaching the same
        # policy to a child cannot reorder the authoritative root pipeline.
        child_policy_specs = [p for p in session_policy_specs if p not in root_policy_specs]
        session_policy_specs = root_policy_specs + child_policy_specs
        all_policy_specs = (
            session_policy_specs + agent_policy_specs + admin_policy_specs + list(required_specs)
        )
    root_conv = (
        conv
        if root_conversation_id == conversation_id
        else next(
            (c for c in tree if c.id == root_conversation_id and isinstance(c, Conversation)),
            None,
        )
    )
    if root_conv is None and conv is not None and root_conversation_id != conversation_id:
        # The tree now includes archived rows, so a missing root means the row
        # is genuinely gone (deleted mid-request). Read once to confirm before
        # deciding — never silently proceed on an absent root.
        root_conv = conversation_store.get_conversation(root_conversation_id)
    initial_labels = _seed_and_load_labels(
        conversation_id=conversation_id,
        label_defs=label_defs,
        conversation_store=conversation_store,
        existing=dict(conv.labels) if conv is not None else {},
    )
    initial_session_state = dict(conv.session_state) if conv is not None else {}
    # The cost-budget approval is per-SESSION: the whole spawn tree shares one
    # soft-threshold gate. A sub-agent runs as its own conversation, so seed its
    # approved-checkpoint from the ROOT conversation — otherwise approving on the
    # parent wouldn't carry to the sub-agent and it would re-ask at the same
    # threshold. Other session_state stays per-conversation; the matching
    # write-back is routed to the root by PolicyEngine.apply_state_updates.
    if root_conversation_id != conversation_id:
        root_state = dict(root_conv.session_state) if root_conv is not None else {}
        for _root_key in (
            SESSION_COST_ASK_APPROVED_STATE_KEY,
            SESSION_COST_UNPRICED_APPROVED_KEY,
        ):
            if _root_key in root_state:
                initial_session_state[_root_key] = root_state[_root_key]
    # Gating is SESSION-wide: seed from the whole spawn-tree total so a
    # sub-agent gates against the session's full spend (parent + siblings),
    # not just its own subtree. The cost read is the enforcement total
    # (in-flight sub-agent spend); see _policy_usage_seed, whose semantics
    # (including the empty seed when the root row is missing) this
    # preserves while reusing the single tree load.
    initial_usage = (
        _normalize_usage_for_engine(_sum_subtree_usage(tree, root_conversation_id))
        if conv is not None and root_conv is not None and not tree_skipped
        else {}
    )
    # Conditional injection (#1a): only compute subtree usage when a
    # subagent_cost_budget policy is present. Per-node DISPLAY-rooted seed:
    # same tree, rooted at the evaluated node instead of the root.
    initial_subtree_usage: dict[str, float] | None = None
    if _needs_subtree_usage(all_policy_specs):
        initial_subtree_usage = (
            _normalize_usage_for_engine(_sum_subtree_usage(tree, conversation_id))
            if conv is not None
            else {}
        )
    # Conditional injection: only load daily cost records when cost-budget
    # policies are present. Find the oldest period across all policies and
    # load daily records from that date forward, so all policies can filter
    # to their own period ranges from a single seed.
    initial_user_daily_cost = None
    oldest_period = _get_cost_policy_oldest_period(all_policy_specs)
    if oldest_period:
        initial_user_daily_cost = _load_user_period_cost(
            conversation_id, conversation_store, period=oldest_period
        )
    # Session model: the conversation's model_override (set when a user
    # picks a model mid-session) wins over the spec's llm.model; None when
    # neither is available and cost policies treat it as undeterminable.
    # A sub-agent session runs the CHILD spec's model, so its declaration
    # (falling back to the root's when the child declares none) is the
    # spec-level default here.
    spec_model = (
        child_spec.llm.model
        if child_spec is not None and child_spec.llm and child_spec.llm.model
        else (spec.llm.model if spec.llm else None)
    )
    initial_model = conv.model_override if conv is not None and conv.model_override else spec_model
    # Pass the full ModelPricing so the engine can price cache-read and
    # cache-write tokens at their own rates via compute_llm_cost(). Check
    # provider config first for custom pricing (self-hosted models), then
    # fall back to catalog. Use the effective model from the session (honors
    # model_override) rather than the static spec model.
    token_pricing: Any = None
    if initial_model:
        # Load provider config to check for custom pricing
        from omnigent.onboarding.provider_config import load_config

        provider_config = load_config()
        # Match the harness running this session; an override wins over the
        # agent's configured executor harness. A sub-agent session runs the
        # CHILD spec's executor.
        spec_harness = (
            child_spec.executor.harness_kind
            if child_spec is not None
            else spec.executor.harness_kind
        )
        harness = (
            conv.harness_override if conv is not None and conv.harness_override else spec_harness
        )
        # Price sessions on non-default providers at their configured rate,
        # not the harness default's. A sub-agent session runs the CHILD
        # spec's executor, so its auth decides the provider identity.
        from omnigent.spec.types import ProviderAuth

        _executor = child_spec.executor if child_spec is not None else spec.executor
        _provider_entry = None
        if (
            isinstance(_executor.auth, ProviderAuth)
            and _executor.auth.name
            and harness is not None
        ):
            try:
                from omnigent.inference_config import load_runtime_inference_config
                from omnigent.onboarding.detected import resolve_named_provider

                _provider_entry = resolve_named_provider(
                    _executor.auth.name, load_runtime_inference_config(provider_config)
                )
                if _provider_entry is None:
                    # A declared provider absent from config silently reverts
                    # to default-provider pricing; surface the misconfiguration.
                    _logger.warning(
                        "session executor names provider %r but it is not "
                        "configured; pricing falls back to the default provider",
                        _executor.auth.name,
                    )
            except Exception:
                # Provider resolution must never break policy pricing; fall back
                # to the default-provider lookup. Warn, not debug: this runs once
                # per policy build, so a broken config is worth surfacing.
                _logger.warning("named-provider lookup failed for pricing", exc_info=True)
        token_pricing = fetch_model_pricing_with_provider(
            initial_model,
            provider_config=provider_config,
            harness=harness,
            provider_entry=_provider_entry,
        )
    server_connection = _resolve_server_llm_connection(server_llm)
    # host_connection carries the per-request caller token (billed to
    # the caller). It takes precedence over the static server-level
    # connection so policy LLM calls are attributed to the right
    # identity. Falls back to server_connection when absent.
    policy_connection = host_connection or server_connection
    llm_client = _build_policy_llm_client(server_llm, policy_connection)
    # Fall back to the server's gateway connection for prompt-policy
    # classifiers (else they default to api.openai.com).
    effective_connection_override = connection_override or server_connection

    # The worker and root rows the tree load read for this request, reused by the watch check.
    watch_loaded_rows = {row.id: row for row in (conv, root_conv) if row is not None}

    def instantiate(policy_spec: PolicySpec) -> Policy:
        fallback = _scheduled_task_policy_fallback(policy_spec)
        worker_review = _worker_watch_skip_review(
            policy_spec,
            conversation=conv,
            harness=_session_harness(conv, child_spec or spec),
            conversation_store=conversation_store,
            loaded_rows=watch_loaded_rows,
        )
        if worker_review is not None:
            fallback = worker_review
        if (
            isinstance(policy_spec, FunctionPolicySpec)
            and fallback is not None
            and conv is not None
            and (automation_factory is not None or automation_delete_review)
        ):
            return FunctionPolicy(
                policy_spec,
                role_automation_review(
                    source=conv,
                    spec=child_spec or spec,
                    factory=automation_factory,
                    conversations=conversation_store,
                    owner=automation_owner,
                    stored_task=automation_task,
                    active_project=automation_project,
                    fallback=fallback,
                    automation_delete_review=automation_delete_review,
                ),
            )
        if worker_review is not None and isinstance(policy_spec, FunctionPolicySpec):
            return FunctionPolicy(policy_spec, worker_review)
        return _instantiate_policy(
            policy_spec, agent_llm=spec.llm, connection_override=effective_connection_override
        )

    return PolicyEngine(
        policies=[instantiate(s) for s in all_policy_specs],
        label_defs=label_defs,
        ask_timeout=_engine_ask_timeout(spec, child_spec),
        conversation_id=conversation_id,
        conversation_title=conv.title if conv is not None else None,
        initial_labels=initial_labels,
        initial_session_state=initial_session_state,
        initial_usage=initial_usage,
        load_usage=(
            partial(_policy_usage_seed, conversation_id, conversation_store)
            if tree_skipped
            else None
        ),
        initial_subtree_usage=initial_subtree_usage,
        initial_user_daily_cost=initial_user_daily_cost,
        token_pricing=token_pricing,
        initial_model=initial_model,
        conversation_store=conversation_store,
        root_conversation_id=root_conversation_id,
        llm_client=llm_client,
    )


def _resolve_server_llm_connection(
    server_llm: LLMConfig | None,
) -> dict[str, str] | None:
    """
    Resolve the server-level LLM connection dict.

    Returns ``server_llm.connection`` directly when present;
    otherwise resolves ``server_llm.profile`` to a Databricks
    workspace connection. ``None`` when no server LLM is
    configured or it declares neither a connection nor a profile.

    :param server_llm: The server-level :class:`LLMConfig` from
        ``RuntimeCaps.llm``, or ``None``.
    :returns: A ``{"base_url", "api_key"}`` dict, or ``None``.
    :raises OSError: When ``profile`` is set but cannot be resolved.
    """
    if server_llm is None:
        return None
    if server_llm.connection is not None:
        return server_llm.connection
    if server_llm.profile is not None:
        return _resolve_databricks_connection(server_llm.profile)
    return None


def _build_policy_llm_client(
    server_llm: LLMConfig | None,
    connection: dict[str, str] | None,
) -> PolicyLLMClient | None:
    """
    Construct a :class:`PolicyLLMClient` from server-level LLM config.

    Returns ``None`` when no server-level ``llm:`` config is present.
    The :class:`~omnigent.llms.client.Client` is instantiated lazily
    here (no constructor args — auth routes per-call via
    ``connection_params``).

    :param server_llm: The server-level :class:`LLMConfig` from
        ``RuntimeCaps.llm``. ``None`` when the server config has no
        ``llm:`` block.
    :param connection: The connection dict already resolved by
        :func:`_resolve_server_llm_connection` (shared with the
        classifier connection-override fallback).
    :returns: A :class:`PolicyLLMClient` wrapping the client with
        pre-bound model/connection/timeout, or ``None``.
    """
    if server_llm is None:
        return None
    from omnigent.llms.client import Client

    primary = _normalize_policy_model(server_llm.model)
    fallbacks = [_normalize_policy_model(m) for m in server_llm.fallback_models]

    # The resolved ``connection`` (api_key / profile creds) is shared
    # across the primary and every fallback. It is provider-specific,
    # so a fallback on a different provider would be handed the wrong
    # credentials. Warn at build time rather than failing mid-request.
    if connection is not None:
        primary_provider = _model_provider(primary)
        mismatched = sorted(
            {_model_provider(m) for m in fallbacks if _model_provider(m) != primary_provider}
        )
        if mismatched:
            _logger.warning(
                "Policy llm: connection is configured for provider %r but "
                "fallback_models target %s; the shared connection likely "
                "won't authenticate those providers. Use same-provider "
                "fallbacks, or rely on environment defaults (no connection).",
                primary_provider,
                mismatched,
            )

    return PolicyLLMClient(
        _client=Client(),
        _model=primary,
        _connection=connection,
        _request_timeout=server_llm.request_timeout,
        _fallback_models=fallbacks,
    )


def _normalize_policy_model(model: str) -> str:
    """
    Apply the ``databricks/`` provider-prefix fixup to bare Databricks ids.

    Bare Databricks models (e.g. ``databricks-claude-sonnet-4-6`` or the
    Unity Catalog ``system.ai.claude-sonnet-4-6``) need the ``databricks/``
    provider prefix so the LLM adapter routes through
    ``DatabricksAdapter`` (Chat Completions) rather than
    ``OpenAIAdapter`` (Responses API). Without this, the request
    hits ``/responses`` on the Databricks gateway → 400. Applied
    uniformly to the primary model and every fallback so the
    fallback path routes the same way as the primary.

    :param model: A model id from the server ``llm:`` config,
        possibly a bare ``databricks-`` or ``system.ai.`` name.
    :returns: The model id with the ``databricks/`` prefix applied
        when needed; otherwise unchanged.
    """
    if "/" not in model and is_databricks_model_id(model):
        return f"databricks/{model}"
    return model


def _model_provider(model: str) -> str:
    """
    Extract the provider prefix from a normalized model id.

    :param model: A provider-prefixed model id, e.g.
        ``"databricks/claude-sonnet-4"`` or ``"openai/gpt-4o-mini"``.
    :returns: The provider segment before the first ``/`` (e.g.
        ``"openai"``), or the whole string when unprefixed.
    """
    return model.split("/", 1)[0] if "/" in model else model


def _resolve_databricks_connection(profile: str) -> dict[str, str]:
    """
    Resolve a Databricks CLI profile to a connection dict.

    Uses
    :func:`~omnigent.runtime.credentials.databricks.resolve_databricks_workspace`
    to resolve the profile to workspace host + bearer token, then
    builds the ``{"base_url": ..., "api_key": ...}`` dict that the
    LLM adapter expects.

    :param profile: The Databricks CLI profile name,
        e.g. ``"my-workspace"``.
    :returns: A connection dict with ``base_url`` (workspace host
        + ``/serving-endpoints``) and ``api_key`` (bearer token),
        e.g. ``{"base_url": "https://host/serving-endpoints",
        "api_key": "dapi..."}``.
    :raises OSError: When the profile cannot be resolved.
    """
    creds = resolve_databricks_workspace(profile)
    return {
        "base_url": creds.host + "/serving-endpoints",
        "api_key": creds.token,
    }


def _instantiate_policy(
    spec: PolicySpec,
    *,
    agent_llm: LLMConfig | None,
    connection_override: dict[str, str] | None = None,
) -> Policy:
    """
    Dispatch a :class:`PolicySpec` to the matching runtime
    :class:`Policy` subclass.

    :param spec: The declarative spec.
    :param agent_llm: The agent-level ``llm:`` config. Used
        as the default backend for :class:`PromptPolicy`
        when the policy didn't declare its own ``llm:``
        override. Unused for Function policies.
    :param connection_override: Forwarded to the prompt classifier
        as a fallback when the policy / agent declare no connection.
    :returns: A :class:`Policy` subclass instance bound to
        the spec.
    :raises NotImplementedError: When ``spec`` is not a
        known :class:`PolicySpec` subclass — parser bug
        protection.
    """
    if isinstance(spec, FunctionPolicySpec):
        return resolve_function_policy(spec)
    raise NotImplementedError(
        f"Policy type {type(spec).__name__} for {spec.name!r} is not "
        f"a known subclass of PolicySpec (FunctionPolicySpec).",
    )


def _build_noop_engine(
    *,
    conversation_id: str,
    conversation_store: ConversationStore,
) -> PolicyEngine:
    """
    Build an engine for an agent with no guardrails declared.

    Kept as a named helper rather than inlined so the
    zero-policy path is grep-able ("why is every phase
    returning ALLOW?" → search for ``_build_noop_engine``).

    :param conversation_id: The conversation for the workflow.
    :param conversation_store: Writes from this engine still
        go through the store — useful if a later turn of the
        same conversation runs under an updated spec that
        does declare guardrails.
    :returns: An engine with zero policies and an empty label
        cache.
    """
    # We still read the persisted labels and session_state (if any)
    # so an engine upgrade mid-conversation sees state its
    # predecessor wrote.
    existing = _load_existing_labels(conversation_id, conversation_store)
    initial_session_state = _load_session_state(conversation_id, conversation_store)
    # Inert here (no policies read usage), but kept identical to the live
    # engine's seed so the "engine usage == session-wide total" invariant
    # holds uniformly across both builders.
    initial_usage = _policy_usage_seed(conversation_id, conversation_store)
    return PolicyEngine(
        policies=[],
        label_defs={},
        ask_timeout=DEFAULT_ASK_TIMEOUT,
        conversation_id=conversation_id,
        initial_labels=existing,
        initial_session_state=initial_session_state,
        initial_usage=initial_usage,
        conversation_store=conversation_store,
    )


def _seed_and_load_labels(
    *,
    conversation_id: str,
    label_defs: dict[str, LabelDef],
    conversation_store: ConversationStore,
    existing: dict[str, str] | None = None,
) -> dict[str, str]:
    """
    Seed declared initial values and return the current snapshot.

    Race-safe across concurrent workflows: only writes keys
    that are missing from the persisted state. If two
    workflows seed simultaneously, the dialect-specific UPSERT
    guarantees one writer wins per (conversation, key) pair
    and the other no-ops.

    :param conversation_id: The conversation to seed.
    :param label_defs: Per-key declarations from the spec.
        Keys with ``initial is None`` are skipped (those
        labels start unset until a policy writes them).
    :param conversation_store: Target for both the read and
        the seed UPSERT.
    :param existing: Pre-loaded current label snapshot, passed by callers
        that already hold the conversation row (saves a re-read).
        ``None`` loads it here.
    :returns: Full post-seed snapshot of the conversation's
        labels.
    """
    reject_policy_label_writes(label_defs)
    if existing is None:
        existing = _load_existing_labels(conversation_id, conversation_store)
    to_seed = {
        key: ldef.initial
        for key, ldef in label_defs.items()
        if ldef.initial is not None and key not in existing
    }
    if to_seed:
        conversation_store.set_labels(conversation_id, to_seed)
        # Re-read to pick up the freshly seeded values plus any
        # writes that landed concurrently from another workflow.
        existing = _load_existing_labels(conversation_id, conversation_store)
    return existing


def _load_existing_labels(
    conversation_id: str,
    conversation_store: ConversationStore,
) -> dict[str, str]:
    """
    Load the current persisted label state.

    Empty dict when the conversation has no labels yet (or
    when the conversation itself does not exist yet — the
    caller is responsible for ordering conversation creation
    before engine build).

    :param conversation_id: Conversation to load.
    :param conversation_store: Store to read from.
    :returns: ``{key: value}`` map. Empty when nothing
        persisted.
    """
    conv = conversation_store.get_conversation(conversation_id)
    if conv is None:
        return {}
    return dict(conv.labels)


def _load_session_state(
    conversation_id: str,
    conversation_store: ConversationStore,
) -> dict[str, Any]:
    """
    Load the current persisted session state.

    Empty dict when the conversation has no session state yet
    (or when the conversation itself does not exist yet — the
    caller is responsible for ordering conversation creation
    before engine build).

    :param conversation_id: Conversation to load,
        e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read from.
    :returns: Session state dict. Empty when nothing persisted.
    """
    conv = conversation_store.get_conversation(conversation_id)
    if conv is None:
        return {}
    return dict(conv.session_state)


# Page size for summing a spawn tree's usage: the root plus the sub-agents one
# bounded tree read covers, so nearly every policy check reads its tree once.
# Bigger trees still page, so none is silently truncated.
_SUBTREE_USAGE_PAGE_SIZE = SPAWN_TREE_READ_CAP + 1

# Usage counters summed across a conversation subtree. Restricted to the
# known numeric keys the PolicyEngine reads so an unexpected key in one
# conversation's persisted usage can't leak into the aggregate.
_SUMMABLE_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_cost_usd",
)


def _merge_by_model(
    aggregate: dict[str, dict[str, float]],
    per_conv: dict[str, Any],
) -> None:
    """
    Deep-merge one conversation's ``by_model`` sub-dict into the subtree aggregate.

    Unions model keys and sums each numeric per-bucket value (the token
    counters and ``total_cost_usd``) within each model, so a parent's
    per-model view folds in sub-agents that ran a different model. Mutates
    ``aggregate`` in place.

    :param aggregate: The running subtree ``by_model`` map being built, keyed
        by raw harness model id, e.g.
        ``{"claude-sonnet-4-6": {"input_tokens": 1200}}``.
    :param per_conv: One conversation's ``session_usage["by_model"]`` dict.
        Non-dict model buckets (malformed persisted data) are skipped.
    """
    for model, bucket in per_conv.items():
        if not isinstance(bucket, dict):
            continue
        agg_bucket = aggregate.setdefault(model, {})
        for key, value in bucket.items():
            # Only sum genuine numerics; ``bool`` is an ``int`` subclass so
            # exclude it explicitly to avoid summing a stray flag as 1.
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                agg_bucket[key] = agg_bucket.get(key, 0.0) + value


def load_session_usage(
    conversation_id: str,
    conversation_store: ConversationStore,
    *,
    root_conversation_id: str | None = None,
) -> dict[str, Any]:
    """
    Load cumulative session usage for a conversation **plus all of its
    sub-agent descendants** (the subtree total).

    A cost-ask policy on a parent must see what its sub-agents spent,
    but each conversation persists only its own usage, so this sums the
    conversation and every conversation it transitively spawned (all
    share one ``root_conversation_id``). Read-only; the per-conversation
    write path is server-side ``_accumulate_session_usage`` /
    ``_persist_native_cumulative_usage``, not this function.

    Public because the server's session snapshot / ``session.usage`` SSE
    use this per-node subtree total to DISPLAY a node's own cost (a
    sub-agent's badge shows only its subtree). Cost GATING does NOT use
    this per-node view — it seeds from the whole-tree total via
    :func:`_policy_usage_seed` (which calls this with the tree root), so a
    sub-agent gates against the full session spend rather than just its own
    subtree.

    :param conversation_id: Conversation to load,
        e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read from.
    :param root_conversation_id: The conversation's tree root, when the
        caller already holds the row. Skips the internal conversation read.
        The root binding is immutable **per row**, not per conversation id:
        a conversation deleted and recreated under the same id gets a new
        row, whose root may differ. A supplied root is therefore validated
        against the tree it produces — if this conversation is not in that
        tree, the caller's row is stale and the root is resolved here
        instead. ``None`` resolves it here from the start.
    :returns: Summed usage dict with keys ``input_tokens``,
        ``output_tokens``, ``total_tokens``, ``total_cost_usd`` (the
        DISPLAY cost sum — statusLine ``S`` for claude-native), and
        ``policy_cost_usd`` (the ENFORCEMENT cost sum — see below; only
        keys present in at least one conversation appear). When any
        conversation in the subtree recorded a per-model breakdown, a
        nested ``by_model`` key maps each raw harness model id to its
        own summed token/cost buckets (folding in sub-agents that ran a
        different model). Empty when the conversation does not exist or
        no usage is recorded. Display callers read ``total_cost_usd``;
        the policy seed (:func:`_policy_usage_seed`) reads
        ``policy_cost_usd`` (both unaffected by ``by_model``).
    """
    usage, _tree = load_session_usage_and_tree_usage(
        conversation_id, conversation_store, root_conversation_id=root_conversation_id
    )
    return usage


def load_session_usage_and_tree(
    conversation_id: str,
    conversation_store: ConversationStore,
    *,
    root_conversation_id: str | None = None,
) -> tuple[dict[str, Any], list[Conversation]]:
    """
    Load a conversation's subtree usage together with the tree it came from.

    :func:`load_session_usage` discards the tree it summed, so a caller that
    needs both — the sums *and* the rows, e.g. to roll up which harnesses ran
    in the tree — would otherwise load it twice. Returning both keeps that to
    one read, and keeps the sums and the rows from the same snapshot rather
    than two.

    :param conversation_id: The conversation to sum, e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read from.
    :param root_conversation_id: The conversation's tree root, when the
        caller already holds the row — validated as in
        :func:`load_session_usage`.
    :returns: ``(usage, tree)`` — the subtree usage dict
        :func:`load_session_usage` would return, and every conversation in
        the tree it was summed from.
    """
    tree = load_session_tree(conversation_id, conversation_store, root_conversation_id)
    return _sum_subtree_usage(tree, conversation_id), tree


def load_session_usage_and_tree_usage(
    conversation_id: str,
    conversation_store: ConversationStore,
    *,
    root_conversation_id: str | None = None,
) -> tuple[dict[str, Any], list[SpawnTreeUsage]]:
    """
    Load a conversation's subtree usage with its tree's hierarchy and usage.

    The sums-only counterpart of :func:`load_session_usage_and_tree`, for
    callers that also sum other nodes of the same tree (each ancestor's
    subtree) but need no other row data. The tree comes from
    :meth:`ConversationStore.list_spawn_tree_usage_page` when the store
    offers it, and otherwise from the full rows :func:`load_session_tree`
    lists.

    :param conversation_id: The conversation to sum, e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read from.
    :param root_conversation_id: The conversation's tree root, when the
        caller already holds the row — validated as in
        :func:`load_session_usage`.
    :returns: ``(usage, tree)`` — the subtree usage dict
        :func:`load_session_usage` returns, and every member of the tree it
        was summed from.
    """
    tree, _root, _paged = _load_verified_tree(
        conversation_id, conversation_store, root_conversation_id, _load_tree_usage_pages
    )
    return _sum_subtree_usage(tree, conversation_id), tree


def load_session_tree(
    conversation_id: str,
    conversation_store: ConversationStore,
    root_conversation_id: str | None = None,
) -> list[Conversation]:
    """
    Load the spawn tree *conversation_id* belongs to, verifying the root.

    One place owns the reuse rule for a caller-supplied tree root, so every
    consumer gets the same guarantee: the tree comes back containing this
    conversation, or the supplied root was stale and is resolved again.

    A caller's ``root_conversation_id`` is immutable **per row**. Deleting a
    conversation and recreating it under the same id produces a new row that
    may sit in a different tree, so a row read earlier in the request can
    name a root this conversation no longer belongs to. Rather than trust it
    or re-read unconditionally, the supplied root is checked against the
    tree it produced — a membership test on rows already in memory, so the
    happy path costs nothing and the stale path costs one read.

    :param conversation_id: The conversation whose tree is wanted,
        e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read from.
    :param root_conversation_id: Caller-supplied tree root, validated as
        above. ``None`` resolves the root here.
    :returns: Every conversation in the tree (root plus all descendants,
        archived included). Empty when the conversation does not exist.
    """
    return load_verified_session_tree(
        conversation_id, conversation_store, root_conversation_id
    ).rows


@dataclass(frozen=True)
class VerifiedSessionTree:
    """A spawn tree together with what is known about how it was loaded.

    :param rows: Every conversation in the tree, archived included. Empty
        when the conversation does not exist.
    :param root_conversation_id: The root the rows were actually loaded
        from, which is not necessarily the one the caller suggested.
    :param paged: Whether the listing needed more than one page. Rows on an
        earlier page were read before rows on a later one, so for a paged
        tree "the tree read is newer than the caller's row" holds for the
        tree as a whole but not for any individual row in it.
    """

    rows: list[Conversation]
    root_conversation_id: str
    paged: bool


def load_verified_session_tree(
    conversation_id: str,
    conversation_store: ConversationStore,
    root_conversation_id: str | None = None,
) -> VerifiedSessionTree:
    """
    Load a spawn tree and report the root it came from.

    Same verification as :func:`load_session_tree`, but callers that derive
    more than the sums from a tree — the tree root itself, the policies
    attached to that root — need to know which root was used, because a
    supplied one may have been discarded. Deriving those from the caller's
    root while taking the rows from a corrected tree mixes two epochs.

    :param conversation_id: The conversation whose tree is wanted.
    :param conversation_store: Store to read from.
    :param root_conversation_id: Caller-supplied root, treated as a hint.
    :returns: The rows, the root they came from, and whether it paged.
    """
    rows, root, paged = _load_verified_tree(
        conversation_id, conversation_store, root_conversation_id, _load_tree_pages
    )
    return VerifiedSessionTree(rows, root, paged)


_TreeRow = TypeVar("_TreeRow", bound=Conversation | SpawnTreeUsage)


def _load_verified_tree(
    conversation_id: str,
    conversation_store: ConversationStore,
    root_conversation_id: str | None,
    load_pages: Callable[[str, ConversationStore], tuple[list[_TreeRow], bool]],
) -> tuple[list[_TreeRow], str, bool]:
    """
    Load a spawn tree with *load_pages*, verifying a caller-supplied root.

    The root check :func:`load_verified_session_tree` describes, shared by
    the full-row and the usage-only tree reads.

    :param conversation_id: The conversation whose tree is wanted.
    :param conversation_store: Store to read from.
    :param root_conversation_id: Caller-supplied root, treated as a hint.
    :param load_pages: Reads every member of the tree under a given root,
        returning ``(rows, paged)``.
    :returns: ``(rows, root, paged)`` — the members, the root they came
        from, and whether the read paged.
    """
    if root_conversation_id is None:
        conv = conversation_store.get_conversation(conversation_id)
        if conv is None:
            return [], conversation_id, False
        root_conversation_id = conv.root_conversation_id
        rows, paged = load_pages(root_conversation_id, conversation_store)
        return rows, root_conversation_id, paged

    rows, paged = load_pages(root_conversation_id, conversation_store)
    if any(c.id == conversation_id for c in rows):
        return rows, root_conversation_id, paged
    # Not in the tree the supplied root produced: either this conversation
    # is gone, or it now lives in a different tree. Resolve it once.
    conv = conversation_store.get_conversation(conversation_id)
    if conv is None:
        return [], root_conversation_id, paged
    if conv.root_conversation_id == root_conversation_id:
        return rows, root_conversation_id, paged
    rows, paged = load_pages(conv.root_conversation_id, conversation_store)
    return rows, conv.root_conversation_id, paged


def _sum_subtree_usage(
    tree: Sequence[Conversation | SpawnTreeUsage],
    conversation_id: str,
) -> dict[str, Any]:
    """
    Sum usage across the subtree of *tree* rooted at *conversation_id*.

    Pure aggregation over an already-loaded spawn tree — no store reads.
    :func:`build_policy_engine` loads the tree once and derives both the
    session-wide gating seed (rooted at the tree root) and the per-node
    subtree seed (rooted at the evaluated node) from the same list;
    :func:`load_session_usage` wraps this for callers that start from a
    conversation id. See :func:`load_session_usage` for the shape of the
    returned dict.

    :param tree: All members of the spawn tree, as full rows or as
        :class:`SpawnTreeUsage`; order-independent.
    :param conversation_id: The subtree root to sum from.
    :returns: Summed usage dict (see :func:`load_session_usage`).
    """
    subtree_ids = _subtree_conversation_ids(tree, conversation_id)
    totals: dict[str, Any] = {}
    # Per-model breakdown summed across the subtree, parallel to the flat sums.
    by_model_totals: dict[str, dict[str, float]] = {}
    # Enforcement cost total, accumulated alongside the display sums so the
    # policy seed can pick it without a second tree pass.
    policy_cost_total = 0.0
    any_policy_cost = False
    for tree_conv in tree:
        if tree_conv.id not in subtree_ids:
            continue
        session_usage = tree_conv.session_usage
        for key in _SUMMABLE_USAGE_KEYS:
            value = session_usage.get(key)
            if value is not None:
                totals[key] = totals.get(key, 0.0) + value
        # Per-model sub-dict (nested ``by_model`` key) is ignored by the flat
        # ``_SUMMABLE_USAGE_KEYS`` loop above; merge it separately so the flat
        # sum (used by policy gating) stays unchanged and backward-compatible.
        per_conv_by_model = session_usage.get("by_model")
        if isinstance(per_conv_by_model, dict):
            _merge_by_model(by_model_totals, per_conv_by_model)
        # Enforcement cost: prefer this conversation's ``policy_cost_usd``
        # (claude-native's real-time figure incl. in-flight sub-agent spend),
        # else its displayed ``total_cost_usd`` (codex-native / relay don't
        # post the split). Kept separate from the ``total_cost_usd`` sum
        # above so the badge keeps the authoritative statusLine total.
        per_conv_policy_cost = session_usage.get("policy_cost_usd")
        if per_conv_policy_cost is None:
            per_conv_policy_cost = session_usage.get("total_cost_usd")
        if per_conv_policy_cost is not None:
            policy_cost_total += per_conv_policy_cost
            any_policy_cost = True
    if any_policy_cost:
        totals["policy_cost_usd"] = policy_cost_total
    if by_model_totals:
        totals["by_model"] = by_model_totals
    return totals


def _policy_usage_seed(
    conversation_id: str,
    conversation_store: ConversationStore,
) -> dict[str, float]:
    """
    SESSION-WIDE usage seed for the :class:`PolicyEngine`; cost = ENFORCEMENT total.

    Cost gating caps the **session** (the whole spawn tree), so this seeds
    from the tree-wide total — the spend rooted at ``root_conversation_id``
    — not just the subtree rooted at the node being evaluated. A sub-agent
    gated on its own subtree would miss its parent's and siblings' spend, so
    the session could overshoot its budget while the orchestrator parent is
    parked (it makes no tool calls, so its own gate never fires). For the
    root conversation this equals the per-node subtree (its subtree IS the
    whole tree), so only sub-agents change behavior.

    The cost the gate reads (``total_cost_usd`` in the returned seed) is the
    ENFORCEMENT total — ``policy_cost_usd`` when present (claude-native's
    real-time figure that reflects in-flight sub-agent spend while the
    displayed statusLine ``S`` is frozen), falling back to the displayed
    ``total_cost_usd`` for harnesses that don't post the split (codex-native,
    relay). The ``policy_cost_usd`` key is then dropped so the engine's usage
    context carries only the standard counters. Display callers use
    :func:`load_session_usage` directly (per-node subtree, authoritative
    ``total_cost_usd`` = ``S``), which is why the cost-budget gate can read a
    higher in-flight / session-wide total than a node's badge shows mid-turn.

    :param conversation_id: Conversation to seed the engine for, e.g.
        ``"conv_child"`` (a sub-agent) or ``"conv_root"`` (the session root).
    :param conversation_store: Store to read the tree usage from.
    :returns: Whole-tree usage seed dict; when an enforcement cost exists its
        ``total_cost_usd`` is the enforcement total and no ``policy_cost_usd``
        key remains. Empty when the conversation is absent or no usage is
        recorded.
    """
    conv = conversation_store.get_conversation(conversation_id)
    if conv is None:
        return {}
    # A top-level row's ``root_conversation_id`` is its own id, so the root we
    # are about to sum names itself as its root — pass it and the loader skips
    # re-reading that row (it still verifies the hint, so a stale one heals).
    usage = load_session_usage(
        conv.root_conversation_id,
        conversation_store,
        root_conversation_id=conv.root_conversation_id,
    )
    return _normalize_usage_for_engine(usage)


@restart_on_stale_cursor
def _load_tree_conversations(
    root_conversation_id: str,
    conversation_store: ConversationStore,
) -> list[Conversation]:
    """
    Page through every conversation in one spawn tree.

    Returns all conversations sharing ``root_conversation_id`` (the
    root plus every sub-agent, any ``kind``), paginating so a large
    tree is not silently truncated. The ``root_conversation_id`` column
    is indexed, so this is a bounded indexed scan per page. A delete
    landing on the page cursor mid-walk restarts the walk (via
    :func:`restart_on_stale_cursor`) instead of silently dropping the
    remaining rows — a truncated tree under-counts spend and can move a
    budget gate.

    :param root_conversation_id: The tree's root conversation id (every
        conversation in a spawn tree shares it), e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read from.
    :returns: All conversations in the tree, in store order.
    """
    convs: list[Conversation] = []
    after: str | None = None
    while True:
        page = conversation_store.list_conversations(
            limit=_SUBTREE_USAGE_PAGE_SIZE,
            after=after,
            # None disables the kind filter so sub_agent conversations
            # (not just "default") are included in the tree.
            kind=None,
            root_conversation_id=root_conversation_id,
            # Archived conversations still hold spend, and archiving must not
            # move a budget gate: excluding them let an archive-after-preload
            # (or an archived mid-tree node, which orphaned its descendants
            # from the walk) seed the enforcement total as $0 and ALLOW a tool
            # call over budget. The tree is an accounting structure, not a
            # user-facing listing.
            include_archived=True,
        )
        convs.extend(page.data)
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id
    return convs


@restart_on_stale_cursor
def _load_tree_pages(
    root_conversation_id: str,
    conversation_store: ConversationStore,
) -> tuple[list[Conversation], bool]:
    """
    Page through a spawn tree, reporting whether more than one page was read.

    A delete landing on the page cursor mid-walk restarts the walk (via
    :func:`restart_on_stale_cursor`) instead of silently dropping the
    remaining rows — a truncated tree under-counts spend and can move a
    budget gate.

    :param root_conversation_id: The tree's root conversation id.
    :param conversation_store: Store to read from.
    :returns: ``(rows, paged)`` — ``paged`` is ``True`` when the listing
        needed a second page, which means the rows do not share one read
        instant.
    """
    convs: list[Conversation] = []
    after: str | None = None
    pages = 0
    while True:
        page = conversation_store.list_conversations(
            limit=_SUBTREE_USAGE_PAGE_SIZE,
            after=after,
            kind=None,
            root_conversation_id=root_conversation_id,
            include_archived=True,
        )
        pages += 1
        convs.extend(page.data)
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id
    return convs, pages > 1


@restart_on_stale_cursor
def _load_policy_tree_pages(
    root_conversation_id: str,
    conversation_store: ConversationStore,
    conversation_id: str,
) -> tuple[list[Conversation | SpawnTreeUsage], bool]:
    """
    Page a spawn tree for :func:`build_policy_engine`, reporting whether it paged.

    Reads :meth:`ConversationStore.list_spawn_tree_for_policy_page` when the store
    offers it: full rows for *conversation_id* and the root, the hierarchy and
    usage for everyone else. Otherwise, or if the store declines partway, lists
    full rows with :func:`_load_tree_pages`. A cursor that leaves the tree
    mid-walk restarts the walk.

    :param root_conversation_id: The tree's root conversation id.
    :param conversation_store: Store to read from. Test doubles that predate the
        read are treated as declining it.
    :param conversation_id: The conversation the engine is built for.
    :returns: ``(rows, paged)`` as :func:`_load_tree_pages` returns them.
    """
    read_page = getattr(conversation_store, "list_spawn_tree_for_policy_page", None)
    if read_page is not None:
        full_row_ids = frozenset({conversation_id, root_conversation_id})
        rows: list[Conversation | SpawnTreeUsage] = []
        after: str | None = None
        pages = 0
        while True:
            page = read_page(
                root_conversation_id,
                full_row_ids=full_row_ids,
                limit=_SUBTREE_USAGE_PAGE_SIZE,
                after=after,
            )
            if page is None:
                break
            pages += 1
            rows.extend(page.data)
            if not page.has_more or page.last_id is None:
                return rows, pages > 1
            after = page.last_id
    full, paged = _load_tree_pages(root_conversation_id, conversation_store)
    return list(full), paged


def _load_tree_usage_pages(
    root_conversation_id: str,
    conversation_store: ConversationStore,
) -> tuple[list[SpawnTreeUsage], bool]:
    """
    Page through a spawn tree's hierarchy and usage, reporting whether it paged.

    Reads :meth:`ConversationStore.list_spawn_tree_usage_page` when the store
    offers it, and otherwise lists full rows with :func:`_load_tree_pages`.

    :param root_conversation_id: The tree's root conversation id.
    :param conversation_store: Store to read from.
    :returns: ``(rows, paged)`` as :func:`_load_tree_pages` returns them.
    """
    loaded = _read_tree_usage_pages(root_conversation_id, conversation_store)
    if loaded is not None:
        return loaded
    rows, paged = _load_tree_pages(root_conversation_id, conversation_store)
    return [SpawnTreeUsage(c.id, c.parent_conversation_id, c.session_usage) for c in rows], paged


@restart_on_stale_cursor
def _read_tree_usage_pages(
    root_conversation_id: str,
    conversation_store: ConversationStore,
) -> tuple[list[SpawnTreeUsage], bool] | None:
    """
    Page a tree through the store's usage read, or report that it has none.

    A store that declines partway through also yields ``None``, so the caller
    lists the whole tree again instead of combining two reads. A cursor that
    leaves the tree mid-walk restarts the walk, as in :func:`_load_tree_pages`.

    :param root_conversation_id: The tree's root conversation id.
    :param conversation_store: Store to read from. Test doubles that predate
        the read are treated as declining it.
    :returns: ``(rows, paged)``, or ``None`` when the store declines.
    """
    read_page = getattr(conversation_store, "list_spawn_tree_usage_page", None)
    if read_page is None:
        return None
    rows: list[SpawnTreeUsage] = []
    after: str | None = None
    pages = 0
    while True:
        page = read_page(root_conversation_id, limit=_SUBTREE_USAGE_PAGE_SIZE, after=after)
        if page is None:
            return None
        pages += 1
        rows.extend(page.data)
        if not page.has_more or page.last_id is None:
            return rows, pages > 1
        after = page.last_id


def _subtree_conversation_ids(
    tree: Sequence[Conversation | SpawnTreeUsage],
    conversation_id: str,
) -> set[str]:
    """
    Collect a conversation id plus all its transitive sub-agent
    descendants within a spawn tree.

    Walking the subtree (rather than summing the whole ``tree``) keeps
    the aggregate correct when the policy is evaluated on a mid-tree
    sub-agent: that node sees its own spend and its children's, but not
    its parent's or siblings'.

    :param tree: All conversations in the spawn tree (from
        :func:`_load_tree_conversations`); order-independent.
    :param conversation_id: The subtree root to walk from,
        e.g. ``"conv_abc123"``.
    :returns: Set of conversation ids in the subtree rooted at
        ``conversation_id`` (always includes ``conversation_id``).
    """
    children_by_parent: dict[str, list[str]] = {}
    for tree_conv in tree:
        if tree_conv.parent_conversation_id is not None:
            children_by_parent.setdefault(tree_conv.parent_conversation_id, []).append(
                tree_conv.id
            )
    subtree: set[str] = set()
    stack = [conversation_id]
    while stack:
        node = stack.pop()
        if node in subtree:
            continue
        subtree.add(node)
        stack.extend(children_by_parent.get(node, []))
    return subtree


def ancestor_ids_from_tree(
    tree: Sequence[Conversation | SpawnTreeUsage],
    conversation_id: str,
) -> list[str]:
    """
    Walk a conversation's ancestor chain inside an already-loaded tree.

    The mirror of :func:`_subtree_conversation_ids`, and public for the
    same reason the tree loader is: the ancestor chain must come from the
    same freshly-read rows as the sums, not from a conversation row the
    caller read earlier. ``parent_conversation_id`` is immutable per row,
    but a conversation deleted and recreated under the same id gets a new
    row with a new parent, so a caller's copy can name a chain that no
    longer exists — and walking it publishes to the wrong sessions.

    Pure: no store reads, and no reads are needed, because a tree already
    contains every row on the chain by construction.

    :param tree: All conversations in the spawn tree (from
        :func:`load_session_tree`); order-independent.
    :param conversation_id: The node to walk upward from,
        e.g. ``"conv_child123"``.
    :returns: Ancestor ids nearest-parent-first. Empty when the node is
        top-level, absent from the tree, or its chain is cyclic.
    """
    by_id = {c.id: c for c in tree}
    ancestors: list[str] = []
    seen = {conversation_id}
    current = by_id.get(conversation_id)
    while current is not None and current.parent_conversation_id is not None:
        parent_id = current.parent_conversation_id
        if parent_id in seen:
            # A cycle makes the whole chain untrustworthy, not just the rest
            # of it: returning the part walked so far would publish a
            # descendant's usage to whichever ids happened to come first.
            return []
        parent = by_id.get(parent_id)
        if parent is None:
            # The parent link points outside this tree. Appending before
            # checking published to a conversation that is not there.
            return []
        ancestors.append(parent_id)
        seen.add(parent_id)
        current = parent
    return ancestors


def _load_default_policy_specs(
    policy_store: PolicyStore | None,
) -> list[PolicySpec]:
    """
    Load enabled server-wide default policies from the store.

    These are policies created via ``POST /v1/policies`` (``session_id IS
    NULL``). They run after agent-spec policies and before YAML-based
    admin policies in the evaluation order.

    Results are cached per workspace for 30 s (see
    :data:`_DEFAULT_POLICY_SPECS_CACHE`) to avoid a ``list_defaults()``
    DB round-trip on every tool-call evaluation. The cache is keyed by
    workspace id so multi-tenant deployments never share results across
    tenants. Call :func:`invalidate_default_policy_specs_cache` after any
    mutation to make changes visible before the TTL expires.

    :param policy_store: The policy store. ``None`` returns an empty list.
    :returns: List of :class:`FunctionPolicySpec` for enabled default
        policies, in ``created_at ASC`` order.
    :raises OmnigentError: If an enabled policy has an unsupported type.
    """
    if policy_store is None:
        return []
    cached = _DEFAULT_POLICY_SPECS_CACHE.get(_DEFAULT_POLICY_SPECS_KEY)
    if cached is not None:
        return cached[0]
    loaded_at = time.monotonic()
    specs: list[PolicySpec] = []
    for policy in policy_store.list_defaults():
        if not policy.enabled:
            continue
        if policy.type != "python":
            # Skip unsupported types with a warning rather than raising.
            # A session-scoped policy of unsupported type fails loudly (blast
            # radius: one session); a default policy of unsupported type would
            # crash engine construction for every session server-wide. Log and
            # skip so a stale or manually-inserted row can't cause an outage.
            _logger.warning(
                "Skipping default policy %r (id=%r): unsupported type %r — "
                "only type='python' can be evaluated. Disable or delete this "
                "policy to suppress this warning.",
                policy.name,
                policy.id,
                policy.type,
            )
            continue
        if not function_policy_handler_allowed(policy.handler, policy.factory_params):
            # A row whose handler is no longer registered would fail engine construction
            # for every session; skip it so one stale row cannot take the server down.
            _logger.warning(
                "Skipping default policy %r (id=%r): handler %r is not registered.",
                policy.name,
                policy.id,
                policy.handler,
            )
            continue
        specs.append(_stored_policy_to_spec(policy))
    _DEFAULT_POLICY_SPECS_CACHE[_DEFAULT_POLICY_SPECS_KEY] = (specs, loaded_at)
    return specs


def invalidate_default_policy_specs_cache() -> None:
    """
    Evict the current workspace's entry from the default-policy specs cache.

    Call this after any mutation (create, update, delete) of a default
    policy so the next :func:`build_policy_engine` call re-reads from the
    DB rather than serving a stale TTL entry. The workspace-scoped cache
    supplies the current workspace and serializes access; if its backing
    store is corrupted it resets itself, so eviction never raises.
    """
    _DEFAULT_POLICY_SPECS_CACHE.pop(_DEFAULT_POLICY_SPECS_KEY, None)


def invalidate_session_policy_specs_cache(conversation_id: str) -> None:
    """
    Evict a conversation's entry from the session policy specs cache.

    Call this after any mutation (create, update, delete) of a session
    policy so the next :func:`build_policy_engine` call re-reads from
    the DB. Scoped to the current workspace context; like the default
    cache, access is serialized and a corrupted backing store resets
    itself instead of raising.

    :param conversation_id: The session whose cache entry to evict,
        e.g. ``"conv_abc123"``.
    """
    _SESSION_POLICY_SPECS_CACHE.pop(conversation_id, None)


def _load_session_policy_specs(
    conversation_id: str,
    policy_store: PolicyStore | None,
) -> list[PolicySpec]:
    """
    Load enabled session policies from the store and convert
    them to :class:`FunctionPolicySpec` instances.

    Results are cached per ``(workspace_id, conversation_id)`` with a
    30 s TTL (see :data:`_SESSION_POLICY_SPECS_CACHE`). Mutations call
    :func:`invalidate_session_policy_specs_cache` for immediate local
    eviction on the replica that handled the change; the TTL is the
    safety net for replicas in a horizontally-scaled deployment that
    never received the invalidation signal. Same-replica mutations
    (including ``sys_add_policy``) still take effect on the next engine
    build via the explicit invalidation; cross-replica propagation is
    bounded to ≤ 30 s.

    Only ``type="python"`` policies are instantiable today. An
    enabled policy of an unsupported type (e.g. ``type="url"``)
    raises :class:`OmnigentError` rather than being skipped, so a
    stored guardrail that never enforces fails loudly.

    :param conversation_id: The session whose policies to load,
        e.g. ``"conv_abc123"``.
    :param policy_store: The session-scoped policy store.
        ``None`` returns an empty list.
    :returns: List of :class:`FunctionPolicySpec` for enabled
        session policies, in ``created_at ASC`` order.
    :raises OmnigentError: If an enabled policy has an unsupported
        ``type`` (e.g. ``type="url"``).
    """
    if policy_store is None:
        return []
    cached = _SESSION_POLICY_SPECS_CACHE.get(conversation_id)
    if cached is not None:
        return cached[0]
    loaded_at = time.monotonic()
    stored = policy_store.list_for_session(conversation_id)
    specs: list[PolicySpec] = []
    for policy in stored:
        if not policy.enabled:
            continue
        specs.append(_stored_policy_to_spec(policy))
    _SESSION_POLICY_SPECS_CACHE[conversation_id] = (specs, loaded_at)
    return specs


def policy_specs_cache_age(
    conversation_id: str,
    policy_store: PolicyStore | None,
    root_conversation_id: str | None = None,
) -> float:
    """
    Return how old the store reads behind a session's cached policy lists are.

    A no-policy answer from :func:`any_policies_apply` is only as fresh as the
    oldest of the default, session, and inherited root lists it read, so
    anything that lets callers reuse that answer must subtract this age. A
    list no longer cached counts as a full cache TTL old.

    :param conversation_id: The session, e.g. ``"conv_abc123"``.
    :param policy_store: The policy store; ``None`` means there are no stored
        policies to go stale.
    :param root_conversation_id: The session's tree root, e.g.
        ``"conv_root"``; a sub-agent's answer also depends on its list.
    :returns: Age in seconds, e.g. ``12.5``.
    """
    if policy_store is None:
        return 0.0
    now = time.monotonic()
    session_ids = {conversation_id, root_conversation_id or conversation_id}
    entries = (
        _DEFAULT_POLICY_SPECS_CACHE.get(_DEFAULT_POLICY_SPECS_KEY),
        *(_SESSION_POLICY_SPECS_CACHE.get(session_id) for session_id in session_ids),
    )
    return max(_POLICY_SPECS_CACHE_TTL_S if entry is None else now - entry[1] for entry in entries)


def _stored_policy_to_spec(policy: StoredPolicy) -> PolicySpec:
    """
    Convert a stored :class:`Policy` entity to a
    :class:`FunctionPolicySpec`.

    For ``type="python"``, creates a :class:`FunctionPolicySpec`
    with a :class:`FunctionRef` pointing at the stored handler
    path and optional factory params. Session policies fire on
    all phases (``on=None``) — the callable itself decides
    whether to act by inspecting ``event["type"]``.

    For ``type="url"``, raises :class:`OmnigentError` (URL policy evaluation
    is unimplemented). A stored policy that never enforces is a silent
    safety hole, so converting an unsupported type fails loudly rather than
    returning ``None``.

    :param policy: The stored session policy entity.
    :returns: A :class:`FunctionPolicySpec`.
    :raises OmnigentError: If the policy ``type`` cannot be evaluated yet
        (e.g. ``type="url"``).
    """
    if policy.type == "python":
        # Persisted rows can predate the API handler allowlist.
        if not function_policy_handler_allowed(policy.handler, policy.factory_params):
            raise OmnigentError(
                f"Policy handler {policy.handler!r} is not a registered policy handler",
                code=ErrorCode.INVALID_INPUT,
            )
        return FunctionPolicySpec(
            name=policy.name,
            # Session policies self-select: on=None means the
            # engine skips phase filtering and always dispatches.
            on=None,
            # Carry the row's owning workspace so a denial can be
            # attributed to it in logs.
            workspace_id=policy.workspace_id,
            function=FunctionRef(
                path=policy.handler,
                arguments=policy.factory_params,
            ),
        )
    # Any non-"python" type (today only "url") cannot be evaluated yet.
    # Reject loudly and fail closed: a stored policy that silently never
    # enforces is worse than a visible failure the operator can act on.
    raise OmnigentError(
        f"Session policy {policy.name!r} (id {policy.id!r}) has unsupported "
        f"type {policy.type!r}; only type='python' policies can be evaluated "
        f"today. URL policy evaluation is a future extension. Remove or "
        f"disable this policy, since storing it does not enforce anything.",
        code=ErrorCode.INVALID_INPUT,
    )


__all__ = [
    "build_policy_engine",
    "invalidate_default_policy_specs_cache",
    "invalidate_session_policy_specs_cache",
]
