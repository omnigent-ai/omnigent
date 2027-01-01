"""Typed contracts for policy function callables.

Defines the exact shapes of the ``event`` dict passed TO a policy
callable and the ``response`` dict returned FROM it. These are
``TypedDict`` definitions — they are not enforced at runtime (the
actual coercion lives in :func:`_coerce_to_policy_result` in
:mod:`omnigent.policies.function`), but they serve as the
authoritative reference for authors implementing policy callables.

Usage in a policy callable::

    from omnigent.policies.schema import PolicyEvent, PolicyResponse


    def my_policy(event: PolicyEvent) -> PolicyResponse | None:
        if event["type"] != "tool_call":
            return None  # abstain
        tool = event["data"].get("tool", "")
        if tool == "dangerous_tool":
            return {"result": "DENY", "reason": "Blocked."}
        return {"result": "ALLOW"}

Two-argument form (with config)::

    def my_policy(event: PolicyEvent, config: dict[str, str]) -> PolicyResponse | None:
        limit = int(config.get("limit", "10"))
        ...

Factory form (with ``factory_params``)::

    def create_policy(limit: int = 10) -> PolicyCallable:
        def evaluate(event: PolicyEvent) -> PolicyResponse | None: ...

        return evaluate
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Literal, Protocol, TypeAlias, TypedDict, cast

if TYPE_CHECKING:
    from omnigent.policies.types import PolicyLLMClient

# ── Event (input to callable) ────────────────────────────────────────────────


class ActorContext(TypedDict, total=False):
    """Identity of the principal executing the request.

    :param run_as: Email of the authenticated user, e.g.
        ``"alice@example.com"``. Empty string when unknown.
    :param client_id: OAuth client ID of the caller. Empty
        string when unknown.
    """

    run_as: str
    client_id: str
    # The server-recorded maximum authority of this input.
    level_cap: str


class UsageContext(TypedDict, total=False):
    """Cumulative LLM token usage and cost for the session.

    Counters are cumulative across the session. ``total_cost_usd`` is
    priced from the model's per-token rates; it is ``0.0`` until the
    first LLM call and stays ``0.0`` when pricing is unavailable for the
    model. Cost-budget policies read it via
    ``event["context"]["usage"]["total_cost_usd"]``.

    :param input_tokens: Total input tokens consumed.
    :param output_tokens: Total output tokens consumed.
    :param total_tokens: Sum of input and output tokens.
    :param total_cost_usd: Cumulative LLM cost in USD, e.g. ``0.0123``.
        ``0.0`` when token pricing is unavailable for the model.
    """

    input_tokens: float
    output_tokens: float
    total_tokens: float
    total_cost_usd: float


# Reserved ``state_updates`` key the per-user daily cost-budget policy
# emits on an ASK so the engine routes the approved checkpoint to the
# ``user_daily_cost.ask_approved_usd`` store column (per user+day)
# instead of the per-conversation ``session_state``. Shared by the
# policy (emits it) and :class:`PolicyEngine.apply_state_updates`
# (intercepts it) so a daily approval persists across the user's
# sessions, not just the one conversation.
USER_DAILY_ASK_APPROVED_STATE_KEY = "_policy_user_daily_ask_approved_usd"

# Reserved ``state_updates`` key the per-session cost-budget policy emits on
# an ASK to record the highest soft checkpoint approved. The cost budget is
# per-SESSION (the whole spawn tree), but a sub-agent runs as its own
# conversation, so :class:`PolicyEngine.apply_state_updates` routes this key
# to the ROOT conversation's ``session_state`` (and the engine seeds it from
# the root). Without that, approving on the parent wouldn't carry to a
# sub-agent and it would re-ask at the same threshold. Shared by the policy
# (emits it) and the engine (routes + seeds it).
SESSION_COST_ASK_APPROVED_STATE_KEY = "_policy_cost_ask_approved_usd"

# Reserved ``state_updates`` key the per-user period cost-budget policy emits
# on an ASK to record the highest soft checkpoint approved for a period.
# Routed by :class:`PolicyEngine.apply_state_updates` to
# ``user_period_cost.ask_approved_usd`` (per user+period) instead of
# the per-conversation ``session_state``. Shared by the policy (emits it) and
# the engine (intercepts it) so a period approval persists across the user's
# sessions, not just the one conversation.
USER_PERIOD_ASK_APPROVED_STATE_KEY = "_policy_user_period_ask_approved_usd"

# Reserved ``state_updates`` key the cost-budget policy emits when the user
# approves continuing despite an unpriced model. Like
# ``SESSION_COST_ASK_APPROVED_STATE_KEY``, routed to the ROOT conversation so
# approving once on the parent covers the whole spawn tree. Value is ``True``
# (a boolean flag, not a float checkpoint).
SESSION_COST_UNPRICED_APPROVED_KEY = "_policy_cost_unpriced_approved"


AUTOMATIC_RUNTIME_STATE_KEYS = frozenset(
    {
        "_policy_spawn_bounds_dispatches",
        "_policy_tool_call_count",
        "_policy_loop_recent_hashes",
    }
)


def is_reserved_state_key(key: str) -> bool:
    """Approval checkpoints require an explicit human approval before writing."""
    return key.startswith("_policy_") or key in {
        "subagent_cost_ask_approved_usd",
        "subagent_cost_over_budget_approved_usd",
    }


class UserDailyCostContext(TypedDict, total=False):
    """The session owner's per-UTC-day LLM cost rollup.

    Injected into the event context when a policy needs it (the per-user
    daily cost-budget policy or period cost-budget policy is configured);
    absent / empty otherwise. For daily budgets, read via
    ``event["context"]["user_daily_cost"]``. For period budgets, read via
    ``event["context"]["user_period_cost"]`` as a list of daily records.

    :param cost_usd: The session owner's accumulated LLM spend (USD)
        for this UTC day, as of this turn's start, e.g. ``0.18``. ``0.0``
        when nothing recorded yet / pricing unavailable.
    :param ask_approved_usd: Highest soft warning checkpoint (USD) the
        owner has already approved continuing past this day, so an
        approved checkpoint does not re-prompt across the owner's
        sessions. ``0.0`` when none approved.
    :param user_id: The session owner the rollup belongs to, e.g.
        ``"alice@example.com"`` — surfaced so the budget policy can name
        whose spend tripped the gate. Absent in single-user mode (no
        owner grant), where messages fall back to an un-named phrasing.
    :param day_utc: The UTC calendar day this record represents, as
        ``"YYYY-MM-DD"``, e.g. ``"2026-08-25"``. Present when this record
        is part of a period cost list.
    :param harness: The harness this record is scoped to, e.g.
        ``"codex-native"``, when the policy is configured for per-harness
        budgets. ``None`` when the policy uses cross-harness budgets
        (summing across all harnesses). Present when this record is part
        of a period cost list.
    """

    cost_usd: float
    ask_approved_usd: float
    user_id: str
    day_utc: str


class EventContext(TypedDict, total=False):
    """Context metadata attached to every policy event.

    :param actor: The identity of the user driving the session.
    :param usage: Cumulative LLM token usage for the session.
    :param subtree_usage: Cumulative LLM usage for this conversation and
        its descendants. Present when subagent cost enforcement is enabled.
    :param user_daily_cost: List of the session owner's daily cost records.
        Each record contains ``cost_usd``, ``ask_approved_usd``, ``day_utc``,
        and ``user_id``. For daily budgets, this contains a single record
        (today). For period budgets (week/month/quarter/year), this contains
        all daily records in the period, which the policy aggregates to
        compute the period total. Present only when a cost-budget policy is
        configured; read via ``event["context"]["user_daily_cost"]``.
    :param model: The model the session is currently using —
        the conversation's ``model_override`` when set (e.g. via a
        mid-session ``/model`` change), else the agent spec's
        ``llm.model``. Absent when the engine could not determine a
        model. Cost-budget policies read it via
        ``event["context"]["model"]`` to gate on the active model
        (e.g. force a downgrade off an expensive model over budget),
        e.g. ``"databricks-claude-opus-4-8"`` or the tier alias
        ``"opus"``.
    :param harness: The harness running the session, e.g.
        ``"codex-native"``, stamped by a native tool hook. ``None`` /
        absent on web / API paths. Lets policies tailor messages to how
        the harness exposes model switching (codex-native is
        terminal-only). Read via ``event["context"]["harness"]``.
    :param labels: Read-only snapshot of the conversation's guardrails
        labels, e.g. ``{"cost_control.plan": "{...}"}``. Populated by
        the server-side engine; empty on paths that don't carry labels
        (the runner-local gate). Read via ``event["context"]["labels"]``.
    :param conversation_id: The conversation this event belongs to.
        Injected by the engine, which already owns this identity.
        Read via ``event["context"]["conversation_id"]``.
    :param conversation_title: The conversation's readable title
        (``Conversation.title``). ``None`` when the conversation has no
        title yet. Read via ``event["context"]["conversation_title"]``.
    :param turn_final: On ``RESPONSE``, the runner relay sets ``True`` for
        the final text segment of a successful turn and ``False`` for
        intermediate segments or failed, cancelled, and incomplete turns.
        ``None`` on other phases and paths that don't distinguish; response
        policies should skip only explicit ``False`` to preserve those
        callers. The relay skips empty and whitespace-only segments.
        Read via ``event["context"]["turn_final"]``.
    :param path_pass: ``True`` while the engine checks one path of a call that
        names several; the call is then checked once as sent with ``False``.
        A rule about the call as a whole should skip path passes. Read via
        ``event["context"]["path_pass"]``.
    :param guarded_task_change: Set only by the MCP proxy for a change that the
        server will check again when the runner submits the write.
    """

    actor: ActorContext
    usage: UsageContext
    subtree_usage: UsageContext
    user_daily_cost: list[UserDailyCostContext]
    # ``str | None`` (not ``str``): the value is ``ctx.model``, which is
    # ``None`` when the engine could not determine a model — the dict carries
    # ``None``, it is not merely absent. Cost policies treat ``None`` as an
    # unknown model (fail closed).
    model: str | None
    harness: str | None
    labels: dict[str, str]
    # ``str | None``: the value is ``ctx.conversation_id``, injected by the
    # engine. ``None`` only in contexts with no engine.
    conversation_id: str | None
    # ``str | None``: the value is ``ctx.conversation_title``, ``None`` when
    # the conversation has no title yet.
    conversation_title: str | None
    # RESPONSE policies skip only explicit False for completion actions;
    # None preserves callers that do not distinguish segments.
    turn_final: bool | None
    path_pass: bool
    guarded_task_change: bool
    claude_sdk_preapproved: bool
    active_watch_count: int


class PolicyEvent(TypedDict, total=False):
    """The event dict passed to a policy callable.

    Shape varies by ``type``:

    - ``"request"``: ``data`` is ``{"user_content": <str>,
      "attachments": [{"filename", "content_type", "text"}, ...]}``:
      the user's typed message plus text attachments and files requiring
      filesystem tools. Text files carry their decoded content; archives,
      Office documents, and databases carry empty ``text`` so a policy can
      inspect their names and types. Read it with :func:`request_user_text` /
      :func:`request_attachments` rather than assuming a bare string;
      those helpers also accept a plain string for backward compatibility.
    - ``"tool_call"``: ``data`` is ``{"name": "<tool-name>",
      "arguments": {...}}``. ``target`` is the tool name.
    - ``"tool_result"``: ``data`` is ``{"result": <tool-output>}``.
      ``target`` is the tool name. ``request_data`` carries
      the original tool-call payload.
    - ``"response"``: ``data`` is the assistant message string.
    - ``"llm_request"``: ``data`` is a dict with the LLM call
      metadata: ``model``, ``messages_count``, ``tools_count``,
      ``system_prompt_preview``, ``last_user_message``.
      Fires per round-trip, not per turn.
    - ``"llm_response"``: ``data`` is a dict with the LLM response
      metadata: ``model``, ``text_preview``, ``tool_calls_count``,
      and optionally ``usage``. Fires per round-trip.

    :param type: Enforcement phase — ``"request"``, ``"tool_call"``,
        ``"tool_result"``, ``"response"``, ``"llm_request"``, or
        ``"llm_response"``.
    :param target: Tool name on ``tool_call`` / ``tool_result``,
        ``None`` on ``request`` / ``response``.
    :param data: Phase-specific payload. See above.
    :param context: Actor identity and usage metadata.
    :param session_state: Mutable per-session key/value store.
        Policies can read accumulated state (e.g. counters,
        flags) set by earlier policies in the same session.
        Mutations are done via ``state_updates`` in the return
        value, not by modifying this dict directly.
    :param llm_client: A
        :class:`~omnigent.policies.types.PolicyLLMClient`
        pre-configured with the server-level LLM credentials,
        or ``None`` when the server has no ``llm:`` config.
        Policy callables that need to make LLM calls (e.g.
        classify prompt difficulty) use this rather than
        constructing their own client.
    :param request_data: On ``tool_result`` phase only — the
        original tool-call payload so the policy can correlate
        request and response.
    """

    type: Literal[
        "request",
        "tool_call",
        "tool_result",
        "response",
        "llm_request",
        "llm_response",
    ]
    target: str | None
    data: object
    context: EventContext
    session_state: dict[str, object]
    llm_client: PolicyLLMClient | None
    request_data: object


# ── Response (output from callable) ──────────────────────────────────────────


class StateUpdateEntry(TypedDict, total=False):
    """A single mutation to the session state.

    :param key: The state key to mutate, e.g. ``"call_count"``.
    :param action: The operation — ``"set"`` overwrites,
        ``"increment"`` adds a numeric delta, ``"delete"``
        removes, ``"append"`` appends to a list.
    :param value: The operand. Required for ``set``,
        ``increment``, ``append``; ignored for ``delete``.
    """

    key: str
    action: Literal["set", "increment", "delete", "append"]
    value: object


class PolicyResponse(TypedDict, total=False):
    """The dict returned by a policy callable.

    Minimal form::

        {"result": "ALLOW"}

    Full form::

        {
            "result": "DENY",
            "reason": "Blocked.",
            "data": <transformed-content>,
            "state_updates": [
                {"key": "call_count", "action": "increment", "value": 1}
            ],
            "set_labels": {"integrity": "0"},
        }

    Returning ``None`` is treated as abstain (equivalent to
    ``{"result": "ALLOW"}``).

    :param result: The verdict — ``"ALLOW"``, ``"DENY"``, or
        ``"ASK"`` (case-insensitive). ``"ALLOW"`` lets the
        action proceed; ``"DENY"`` blocks it; ``"ASK"`` parks
        for user approval.
    :param reason: Human-readable explanation. Shown to the
        user on ``ASK``, included in logs on ``DENY``.
        Optional on ``ALLOW``.
    :param data: Optional replacement payload. When present on
        an ``ALLOW`` result, the enforcement site substitutes
        this value for the original event content (e.g. a
        PII-redacted version of tool arguments).
    :param state_updates: Ordered list of session state
        mutations. Applied by the engine on ``ALLOW`` and
        ``DENY``; withheld on ``ASK`` pending approval.
    :param set_labels: Label key-value writes. Filtered through
        the policy's ``set_labels`` whitelist (if declared).
    """

    result: Literal["ALLOW", "DENY", "ASK"]
    reason: str
    data: object
    state_updates: list[StateUpdateEntry]
    set_labels: dict[str, str]


# ── Callable protocol ────────────────────────────────────────────────────────

_PolicyCallableReturn: TypeAlias = PolicyResponse | Awaitable[PolicyResponse | None] | None


class PolicyCallable(Protocol):
    """Protocol for a one-argument policy callable.

    Accepts an event dict and returns a response dict, a
    :class:`~omnigent.policies.types.PolicyResult`, or
    ``None`` to abstain. May be sync or async.

    Example::

        def my_policy(event: PolicyEvent) -> PolicyResponse | None:
            if event["type"] != "tool_call":
                return None
            return {"result": "ALLOW"}
    """

    def __call__(self, event: PolicyEvent) -> _PolicyCallableReturn:
        raise NotImplementedError


class PolicyCallableWithConfig(Protocol):
    """Protocol for a two-argument policy callable.

    Same as :class:`PolicyCallable` but also receives a
    ``config`` dict (from the spec's ``config:`` block).

    Example::

        def my_policy(
            event: PolicyEvent,
            config: dict[str, str],
        ) -> PolicyResponse | None:
            threshold = int(config.get("threshold", "5"))
            ...
    """

    def __call__(self, event: PolicyEvent, config: dict[str, str]) -> _PolicyCallableReturn:
        raise NotImplementedError


# ── REQUEST-phase data helpers ───────────────────────────────────────────────


def request_user_text(data: object) -> str:
    """Extract the user's typed text from a REQUEST-phase ``event["data"]``.

    Request ``data`` is a dict ``{"user_content", "attachments"}`` from the
    server input gate. Native / opencode hooks may still pass the prompt text
    directly as a bare string, and legacy multimodal input as a content-block
    list — normalize all three to the typed text so request-phase policies read
    it uniformly.

    :param data: The ``event["data"]`` payload at the REQUEST phase.
    :returns: The user's typed message text, or ``""`` when absent.
    """
    if isinstance(data, dict):
        text = data.get("user_content")
        return text if isinstance(text, str) else ""
    if isinstance(data, str):
        return data
    if isinstance(data, list):
        parts = [
            block.get("text", "")
            for block in data
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        return "\n".join(part for part in parts if part)
    return ""


def request_attachments(data: object) -> list[dict[str, object]]:
    """Return the text attachments on a REQUEST-phase ``event["data"]``.

    Each entry is ``{"filename", "content_type", "text"}`` — the decoded text of
    a text-like uploaded file, added by the server input gate. Empty list when
    ``data`` is not the structured request dict.

    :param data: The ``event["data"]`` payload at the REQUEST phase.
    :returns: List of attachment dicts, possibly empty.
    """
    if isinstance(data, dict):
        attachments = data.get("attachments")
        if isinstance(attachments, list):
            return [
                cast("dict[str, object]", attachment)
                for attachment in attachments
                if isinstance(attachment, dict)
            ]
    return []


__all__ = [
    "USER_DAILY_ASK_APPROVED_STATE_KEY",
    "USER_PERIOD_ASK_APPROVED_STATE_KEY",
    "ActorContext",
    "EventContext",
    "PolicyCallable",
    "PolicyCallableWithConfig",
    "PolicyEvent",
    "PolicyResponse",
    "StateUpdateEntry",
    "UsageContext",
    "UserDailyCostContext",
    "request_attachments",
    "request_user_text",
]
