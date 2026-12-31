"""Executor adapter interface for Omnigent.

An Executor translates between the framework's abstract message/tool model
and a concrete LLM or agent harness backend.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import enum
import json
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeAlias, runtime_checkable

from omnigent.runtime.mcp_tool_result import decode_mcp_image_result

# ---------------------------------------------------------------------------
# Type aliases for JSON-shaped executor boundaries
# ---------------------------------------------------------------------------

# Executor-facing conversation message: ``{"role", "content", "metadata",
# "session_id"?, ...}``. The canonical home for the shape that peer executor
# modules currently duplicate file-locally. Heterogeneous JSON keyed by
# string; consumers isinstance-narrow per ``role``.
Message: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# Omnigent tool schema passed to the LLM:
# ``{"name", "description", "parameters" (JSON-Schema)}``.
ToolSpec: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# ``ToolCallRequest.args`` / ``ToolCallComplete.result`` / ``ExecutorConfig
# .extra`` carry arbitrary JSON through from provider SDKs. The inner values
# are opaque at this layer.
ToolArgs: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]
ToolResult: TypeAlias = Any  # type: ignore[explicit-any]
ToolCallMetadata: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]
ExecutorExtra: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]
# ``ExecutorConfig.extra`` key carrying the server conversation id, for executors that
# expose it to a child process.
CONVERSATION_ID_EXTRA_KEY = "conversation_id"
ExecutorUsage: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]
CompactedMessages: TypeAlias = list[Message]

# ``enqueue_session_message`` content — arbitrary user-supplied payload
# (string text or a structured JSON value).
EnqueuedContent: TypeAlias = Any  # type: ignore[explicit-any]


# ``iterate_blocking_stream`` adapts provider-SDK iterators whose item types
# come from third-party libraries (openai, anthropic). We keep the signature
# provider-opaque via this TypeAlias — callers narrow with their own ``cast``
# or per-event isinstance checks, matching the existing peer-file pattern.
ProviderStreamItem: TypeAlias = Any  # type: ignore[explicit-any]


def describe_exception(exc: BaseException) -> str:
    """Return a non-empty, human-readable description of *exc*.

    ``str(exc)`` is empty for several stdlib exceptions raised without a
    message (a bare ``RuntimeError()``, ``TimeoutError()``, etc.). Executors
    that report a failure by ``str(exc)`` then surface a blank error to the
    operator (issue #4281: "inner executor error: " with no detail). Fall back
    to ``repr(exc)`` — which always includes the class name — so a failure is
    never reported without at least naming its type.

    :param exc: The exception to describe.
    :returns: ``str(exc)`` when non-empty, otherwise ``repr(exc)``.
    """
    return str(exc) or repr(exc)


# Receives the usage of a turn that ends without a terminal event, such as one
# a harness watchdog cancels; set by the harness adapter around ``run_turn``.
_unterminated_turn_usage_sink: contextvars.ContextVar[Callable[[ExecutorUsage], None] | None] = (
    contextvars.ContextVar("unterminated_turn_usage_sink", default=None)
)


@contextlib.contextmanager
def collect_unterminated_turn_usage(sink: Callable[[ExecutorUsage], None]) -> Iterator[None]:
    """
    Route reporters from :func:`unterminated_turn_usage_reporter` here to *sink*.

    :param sink: Called with the usage of model calls a turn made before it
        ended without a terminal event, e.g. ``{"input_tokens": 120}``.
    """
    token = _unterminated_turn_usage_sink.set(sink)
    try:
        yield
    finally:
        _unterminated_turn_usage_sink.reset(token)


def unterminated_turn_usage_reporter() -> Callable[[ExecutorUsage], None]:
    """
    Return where this turn reports usage if it ends without a terminal event.

    Call it when the turn starts: a generator closed later may run in another
    turn's context. Outside :func:`collect_unterminated_turn_usage` the
    reporter discards the usage.

    :returns: A callable taking usage shaped like :attr:`TurnComplete.usage`.
    """
    return _unterminated_turn_usage_sink.get() or (lambda _usage: None)


@runtime_checkable
class _ClosableIterator(Protocol):
    """Iterator that may optionally expose a ``close`` method.

    Provider SDK streams (OpenAI ``Stream``, Anthropic event streams, etc.)
    implement the iterator protocol and usually expose ``close`` for early
    termination. Declaring it as a Protocol lets ``iterate_blocking_stream``
    call ``close`` without a ``getattr(..., "close", ...)`` detour.
    """

    def close(self) -> None: ...


class InterruptOutcome(enum.Enum):
    """Distinguish an interrupted turn from one that had already finished."""

    FAILED = "failed"
    INTERRUPTED = "interrupted"
    ALREADY_FINISHED = "already_finished"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class ExecutorConfig:
    """Per-turn configuration handed to an :class:`Executor`.

    :param model: The backend-specific model identifier (e.g.
        ``"databricks-claude-sonnet-4"`` or ``"gpt-5.3-codex"``), or
        ``None`` when no model has been pinned by the agent spec — each
        executor picks its own default in that case.
    :param temperature: Sampling temperature forwarded to the LLM.
    :param max_tokens: Upper bound on generated tokens for a single
        model response.
    :param extra: Arbitrary executor-specific kwargs merged into the
        underlying SDK call, e.g. ``{"stepwise_internal_turns": True}``.
    :param factory_role_automation: Server-resolved active Factory role signal, or
        ``None`` to keep the executor's last value. Kept out of ``extra`` so it never
        reaches a provider request.
    """

    model: str | None = None
    temperature: float = 0.0
    max_tokens: int = 100000
    extra: ExecutorExtra = field(default_factory=dict)
    factory_role_automation: bool | None = None


# ---------------------------------------------------------------------------
# Events yielded by an executor during a turn
# ---------------------------------------------------------------------------


@dataclass
class ExecutorEvent:
    """Base class for events from an executor."""


@dataclass
class ExecutorWait(ExecutorEvent):
    """A checked external prerequisite is still pending before input delivery.

    Yield after each successful prerequisite check to refresh only the idle
    watchdog. This is neither model progress nor user-visible output, and must
    not extend the absolute turn limit or acknowledge delivery. The next turn
    heartbeat reports the input held, so the server's receipt deadline waits.
    """


@dataclass
class TextChunk(ExecutorEvent):
    """Streaming text output.

    :param text: The incremental assistant text delta emitted by the
        executor. Always a real string — empty strings are never yielded
        so downstream renderers don't waste frames on no-ops.
    """

    text: str


@dataclass
class ReasoningChunk(ExecutorEvent):
    """Streaming reasoning / chain-of-thought output.

    The workflow's ``_event_to_sse_dict`` maps this onto the
    ``response.reasoning_text.delta`` / ``response.reasoning.started`` SSE
    events.

    :param delta: The incremental reasoning text. Empty string for a
        ``"reasoning_started"`` marker emitted when a reasoning block
        opens but its content is encrypted/redacted (so no further
        deltas follow).
    :param event_type: One of ``"reasoning_text"``,
        ``"reasoning_summary"``, or ``"reasoning_started"``.
    """

    delta: str
    event_type: str


@dataclass
class ToolCallRequest(ExecutorEvent):
    """The LLM wants to call a tool.

    :param name: The tool's registered name, e.g. ``"sql_query"``.
    :param args: JSON-shaped arguments the LLM supplied for the call,
        e.g. ``{"query": "SELECT 1"}``.
    :param metadata: Executor-supplied per-call metadata (call id,
        provider-native fields, etc.). Opaque to the Session layer.
    """

    name: str
    args: ToolArgs = field(default_factory=dict)
    metadata: ToolCallMetadata = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutorRuntimeConnection:
    """A connected client lifetime, separate from provider attestation and admission."""

    id: str
    harness: str
    session_key: str


@dataclass(frozen=True)
class NativeTurnAcceptance:
    """Native RPC acceptance, scoped to the real session and thread.

    ``response_id`` uses the native status identity, independently of the
    generic harness request's response ID.
    """

    session_id: str
    thread_id: str
    response_id: str


@dataclass
class TurnComplete(ExecutorEvent):
    """The LLM has finished its turn with a final text response.

    :param response: The final assistant text for the turn, or ``None``
        when the turn ended without producing text (e.g.
        ``continue_turn=True`` continuation signals, or harness runs
        that hit an internal turn cap without yielding text). ``None``
        is distinct from an explicit empty string, which means "the
        model produced no text on purpose."
    :param modified_by_policy: True when output policy evaluation
        rewrote or blocked the response.
    :param continue_turn: True when the executor is signalling that it
        has more work to do in another internal turn and the Session
        should loop back without emitting an assistant message yet.
    :param usage: Provider-reported token usage for this turn, or
        ``None`` when the executor does not report usage. Known keys:
        ``"input_tokens"``, ``"output_tokens"``, ``"total_tokens"``,
        ``"cache_read_input_tokens"``, ``"cache_creation_input_tokens"``.
        e.g. ``{"input_tokens": 1523, "output_tokens": 847,
        "total_tokens": 2370}``.
    """

    response: str | None = None
    modified_by_policy: bool = False
    continue_turn: bool = False
    usage: ExecutorUsage | None = None
    native_acceptance: NativeTurnAcceptance | None = None
    framework_context_injected: bool | None = None
    framework_context_ids: list[str] | None = None
    runtime_connection: ExecutorRuntimeConnection | None = None


class ToolCallStatus(str, enum.Enum):
    SUCCESS = "success"
    ERROR = "error"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


@dataclass
class ToolCallComplete(ExecutorEvent):
    """A tool call has finished executing (emitted by Session, not Executor).

    :param name: The tool's registered name, e.g. ``"sql_query"``.
    :param status: Outcome of the call — SUCCESS / ERROR / BLOCKED /
        CANCELLED.
    :param result: Raw tool return value (JSON-serialisable or an SDK
        payload). Preserved untouched for downstream consumers.
    :param error: Human-readable error message when ``status`` is not
        SUCCESS, otherwise ``None``. ``None`` (not ``""``) indicates
        "no error to report"; callers that render errors already
        branch on status before reading this field.
    :param duration_ms: Wall-clock tool execution time in milliseconds.
    :param metadata: Per-call metadata mirroring
        :attr:`ToolCallRequest.metadata` — primarily the
        provider-native ``call_id`` so downstream consumers can
        pair this completion with its originating request.
    """

    name: str
    status: ToolCallStatus = ToolCallStatus.SUCCESS
    result: ToolResult = None
    error: str | None = None
    duration_ms: float = 0.0
    metadata: ToolCallMetadata = field(default_factory=dict)


@dataclass
class CompactionStarted(ExecutorEvent):
    """The harness detected that compaction is about to begin.

    Emitted as soon as the compaction signal is received, before the
    compacted state is available.  Allows clients to show a progress
    indicator while compaction is in flight.
    """


@dataclass
class CompactionFailed(ExecutorEvent):
    """A compaction announced by :class:`CompactionStarted` produced nothing.

    The history is unchanged; clients dismiss the progress indicator.
    """


@dataclass
class CompactionComplete(ExecutorEvent):
    """The harness compacted its internal context.

    The runner persists this as a compaction item so resumed sessions
    receive pre-compacted history.

    :param summary: Text summary of the compacted conversation.
    :param token_count: Estimated token count of the summary.
    :param model: Model used for summarization, or None if truncation-based.
    :param compacted_messages: The compacted message list that replaces
        the pre-compaction history, stored by the runner so a resumed
        session replays these instead of the full original history.
        ``None`` when the harness cannot export its compacted state
        (e.g. claude-sdk where compaction is internal to the CLI).
    :param covered_item_id: Stored item id of the last input the compacted
        messages cover, e.g. ``"msg_abc123"``. The runner stores the checkpoint
        only while this is the session's newest item. ``None`` when the
        compaction covers everything stored before it.
    """

    summary: str
    token_count: int
    model: str | None = None
    compacted_messages: CompactedMessages | None = None
    covered_item_id: str | None = None


@dataclass
class ModelOptionsReported(ExecutorEvent):
    """The models the agent itself offers in this session, for the model picker.

    :param models: One row per model, ``{"id", "displayName", "isDefault"}``;
        ``isDefault`` marks the model a reset returns to.
    """

    models: list[dict[str, object]]


@dataclass
class SubAgentStarted(ExecutorEvent):
    """A sub-agent the harness agent spawned has begun.

    Surfaced so the runner can mint an Omnigent child session (the web
    "Subagents" panel lists one row per child). ACP has no standardized
    sub-agent signal, so a per-dialect ``AcpSubAgentSource`` normalizes an
    agent's own reporting (e.g. Devin's ``cognition.ai/subagent_*`` ``_meta``)
    into this event — see :mod:`omnigent.inner.acp_subagents`.

    :param child_key: Stable, per-turn-unique id for the sub-agent, used both to
        correlate the later :class:`SubAgentCompleted` and as the idempotency
        key when the child session is minted.
    :param title: Short human label for the row, e.g. ``"mathutils"``.
    :param task: The instruction the sub-agent was given, shown on the row.
    """

    child_key: str
    title: str
    task: str = ""


@dataclass
class SubAgentCompleted(ExecutorEvent):
    """A previously-started sub-agent finished. See :class:`SubAgentStarted`.

    :param child_key: Matches the :attr:`SubAgentStarted.child_key`.
    :param ok: Whether the sub-agent reported success.
    :param summary: The sub-agent's closing summary, shown on the child row.
    """

    child_key: str
    ok: bool = True
    summary: str = ""


@dataclass
class SubAgentToolCall(ExecutorEvent):
    """A tool call an ACP sub-agent ran, to append to its child transcript.

    Distinct from :class:`ToolCallRequest`, which renders in the *parent* stream:
    this is a call the sub-agent made inside its delegated work, routed to the
    sub-agent's own child session by :attr:`child_key`. See
    :mod:`omnigent.inner.acp_subagents`.

    :param child_key: Matches the owning :attr:`SubAgentStarted.child_key`.
    :param call_id: The tool call's id, used as the child item's ``call_id``.
    :param name: Human tool label for the card, e.g. ``"Wrote mathutils.py"``.
    :param args: The tool's arguments (its raw input).
    """

    child_key: str
    call_id: str
    name: str
    args: ToolArgs = field(default_factory=dict)


@dataclass
class TurnCancelled(ExecutorEvent):
    """The current assistant turn was cancelled before completion.

    :param usage: Token usage of the model calls the turn made before it was
        cancelled, or ``None`` when nothing was observed. Same shape as
        :attr:`TurnComplete.usage`. The calls were spent, so the session's
        cost counts them.
    """

    reason: str = "user_cancelled"
    phase: str = "model"
    usage: ExecutorUsage | None = None
    runtime_connection: ExecutorRuntimeConnection | None = None


@dataclass
class ExecutorError(ExecutorEvent):
    """Something went wrong.

    :param message: Human-readable description of the failure, always
        populated by the emitting executor.
    :param retryable: ``True`` when the failure represents a transient
        turn-level error the provider/harness might succeed on retry,
        e.g. a codex app-server ``turn/failed`` or ``method == "error"``
        carrying a tool exit code. ``False`` (default) for harness-level
        failures (auth, SDK crash, protocol violation) that would recur.
        Consumed by the omnigent workflow to pick between
        :class:`RetryableLLMError` and :class:`PermanentLLMError`.
    :param usage: Token usage the executor observed before the turn
        failed, or ``None`` when nothing was observed. Same shape as
        :attr:`TurnComplete.usage`. The session's cost counts it, and
        ``context_tokens`` (window fill) keeps the context-occupancy meter
        from freezing at the previous turn's value when a turn dies after
        the model call started.
    :param preserve_session: The executor released its per-call resources and is
        safe to reuse without teardown. Native submission bridges may preserve
        independently running work after a lost reply. Defaults to ``False``.
    :param code: Semantic failure code the turn error should carry, e.g.
        ``"databricks_sign_in_pending"``. ``None`` lets the harness adapter
        fall back to its generic classification of the failure.
    :param title: Short headline for the error card, e.g. ``"Codex is waiting
        for a sign-in"``, or ``None``.
    :param remediation: Concrete next step for the user, e.g. the sign-in link
        and code, or ``None``.
    :param undelivered: ``True`` when the failure happened before the harness
        received the message (a launcher sign-in prompt, a missing bridge, a
        prompt that never rendered), so the message never reached the
        transcript and its sender's queued copy is the only record of it.
        ``False`` (default) once the harness may have accepted it.
    :param framework_context_injected: Acknowledged context insertion before a
        later input failure. This does not confirm a successful model turn.
    """

    message: str
    retryable: bool = False
    usage: ExecutorUsage | None = None
    preserve_session: bool = False
    code: str | None = None
    title: str | None = None
    remediation: str | None = None
    undelivered: bool = False
    runtime_connection: ExecutorRuntimeConnection | None = None
    framework_context_injected: bool | None = None


def _close_stream_quietly(stream: Iterator[ProviderStreamItem]) -> None:
    """Close ``stream`` if it exposes a ``close`` method, swallowing errors.

    Direct attribute access via the ``_ClosableIterator`` Protocol narrowing
    keeps mypy's attr-defined check honest (no ``getattr`` detour).
    """
    if isinstance(stream, _ClosableIterator):
        with contextlib.suppress(Exception):
            stream.close()


# Queue signals produced by the background worker in ``iterate_blocking_stream``.
# Modelled as typed dataclass variants so mypy can exhaustively narrow without
# a stringly-typed ``("kind", payload)`` tuple.
@dataclass(frozen=True)
class _StreamItem:
    payload: ProviderStreamItem


@dataclass(frozen=True)
class _StreamError:
    exc: BaseException


@dataclass(frozen=True)
class _StreamDone:
    pass


async def iterate_blocking_stream(
    stream: Iterator[ProviderStreamItem],
) -> AsyncIterator[ProviderStreamItem]:
    """Bridge a blocking Python iterator into the async world.

    Some provider SDKs expose synchronous streaming iterators. Iterating them
    directly inside ``async def run_turn()`` blocks the event loop and makes
    interactive UIs feel frozen. This helper consumes such iterators on a
    dedicated background thread and forwards items through a thread-safe
    queue without depending on the loop's default executor.
    """
    import queue as sync_queue

    signal_queue: sync_queue.Queue[_StreamItem | _StreamError | _StreamDone] = sync_queue.Queue()
    stop = threading.Event()

    def _worker() -> None:
        try:
            for item in stream:
                if stop.is_set():
                    break
                signal_queue.put(_StreamItem(payload=item))
        except Exception as exc:  # noqa: BLE001 — stream worker forwards any exception to the caller thread
            signal_queue.put(_StreamError(exc=exc))
        finally:
            _close_stream_quietly(stream)
            signal_queue.put(_StreamDone())

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        while True:
            try:
                signal = signal_queue.get_nowait()
            except sync_queue.Empty:
                await asyncio.sleep(0.001)
                continue
            if isinstance(signal, _StreamItem):
                yield signal.payload
                continue
            if isinstance(signal, _StreamError):
                raise signal.exc
            return
    finally:
        stop.set()
        _close_stream_quietly(stream)
        thread.join(timeout=0.5)


@dataclass(frozen=True)
class MessageSplit:
    """Result of separating a message list into its persisted and transient halves.

    :param persisted: The leading messages that belong to the session's
        durable history. Executors that advance a history cursor count
        only these.
    :param transient: The trailing framework-injected messages (e.g. the
        unread-inbox notice) that are delivered to the executor for this
        turn but are NOT stored in the session's persistent history.
    """

    persisted: list[Message]
    transient: list[Message]


def without_tool_history(messages: list[Message]) -> list[Message]:
    """Drop ``tool_call`` / ``tool_result`` items, which only a fresh-session replay uses."""
    return [msg for msg in messages if msg.get("role") not in ("tool_call", "tool_result")]


def recorded_call_id(message: Message) -> str | None:
    """Return the ``call_id`` a tool history message recorded, if any."""
    metadata = message.get("metadata")
    call_id = metadata.get("call_id") if isinstance(metadata, dict) else None
    return call_id if isinstance(call_id, str) and call_id else None


# The user message the runner appends to history after an interrupted turn.
INTERRUPTION_MARKER_TEXT = (
    "[System: interrupted]\n"
    "The user interrupted and abandoned their previous request (the user "
    "message immediately before this one). Do not resume or act on that "
    "interrupted request unless the user asks for it again; treat the next "
    "user message as the current instruction. The preceding assistant "
    "message may be incomplete."
)


def is_interruption_marker(message: Message) -> bool:
    """Whether *message* is the runner's :data:`INTERRUPTION_MARKER_TEXT` message."""
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
        content = content[0].get("text")
    return content == INTERRUPTION_MARKER_TEXT


def pending_interruption_marker(messages: list[Message]) -> str | None:
    """Return the interruption marker when a trailing user message before the latest is one.

    A native session kept across an interrupt has not received the marker, so a
    resumed turn must send it ahead of the latest user input.
    """
    if not messages or messages[-1].get("role") != "user":
        return None
    for message in reversed(messages[:-1]):
        if message.get("role") != "user":
            return None
        if is_interruption_marker(message):
            return INTERRUPTION_MARKER_TEXT
    return None


def split_transient_tail(
    messages: list[Message],
) -> MessageSplit:
    """Split off trailing transient framework messages from persisted history.

    Some framework-injected messages (e.g. the unread-inbox notice produced by
    ``Session._framework_notice_message``) are appended to the end of the
    message list passed to executors but are NOT stored in the session's
    persistent history. Executors that do incremental delta tracking via a
    history cursor must treat these transient items separately, otherwise the
    cursor lands past the transient item and skips it on the next turn.

    A message is considered transient if its ``metadata`` dict has a truthy
    ``"framework"`` key. Transient items are only recognized at the trailing
    end of the list.

    :param messages: The full list of messages handed to an executor for a
        turn, e.g. ``[{"role": "user", ...}, {"role": "assistant", ...}]``
        optionally followed by framework notice messages.
    :returns: A :class:`MessageSplit` whose ``persisted`` field holds the
        durable-history prefix and whose ``transient`` field holds the
        trailing framework messages (possibly empty).
    """
    split_idx = len(messages)
    while split_idx > 0:
        meta = messages[split_idx - 1].get("metadata", {})
        if isinstance(meta, dict) and meta.get("framework"):
            split_idx -= 1
            continue
        break
    return MessageSplit(
        persisted=messages[:split_idx],
        transient=messages[split_idx:],
    )


@dataclass(frozen=True)
class ToolResultClassification:
    """Outcome of inspecting a tool result payload for UI/event consumption.

    :param status: The :class:`ToolCallStatus` that best describes the
        result (``SUCCESS``, ``ERROR``, ``BLOCKED``, or ``CANCELLED``).
    :param error: A human-readable error message, or the empty string when
        the result is not an error. Preserved as ``""`` (not ``None``) so
        callers can forward it directly into the ``error`` field of
        :class:`ToolCallComplete`, which is also ``str``.
    """

    status: ToolCallStatus
    error: str


def classify_tool_result(
    result: ToolResult,
    *,
    fallback_to_string: bool = False,
) -> ToolResultClassification:
    """Classify a tool result for UI/event consumption.

    :param result: The raw tool result payload to inspect. May be ``None``,
        a primitive, a dict (the common shape, with optional ``error`` /
        ``blocked`` / ``cancelled`` / ``content`` / ``result`` / ``output``
        / ``text`` keys), a list (recursed element-wise), a string
        (optionally JSON), or an SDK object exposing ``model_dump`` /
        ``__dict__``.
    :param fallback_to_string: When True, treat opaque payloads (non-JSON
        strings, objects with no recognizable error shape) as errors and
        surface their string form. Used when the caller already knows the
        tool failed (e.g. Claude SDK's ``is_error`` flag) but the payload
        doesn't self-describe as an error.
    :returns: A :class:`ToolResultClassification` whose ``status`` is the
        inferred :class:`ToolCallStatus` and whose ``error`` is the
        extracted message (``""`` when no error was found).
    """
    if result is None:
        return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")

    if isinstance(result, dict):
        if result.get("cancelled"):
            return ToolResultClassification(
                status=ToolCallStatus.CANCELLED,
                error=str(result.get("reason", "cancelled")),
            )
        if result.get("error"):
            return ToolResultClassification(
                status=ToolCallStatus.ERROR,
                error=str(result["error"]),
            )
        if result.get("blocked"):
            return ToolResultClassification(
                status=ToolCallStatus.BLOCKED,
                error=str(result.get("reason", "BLOCKED")),
            )
        image_result = decode_mcp_image_result(result)
        if image_result is not None:
            if not image_result.is_error:
                return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")
            text = "\n".join(
                str(block["text"]) for block in image_result.content if block["type"] == "text"
            )
            return ToolResultClassification(
                status=ToolCallStatus.ERROR,
                error=text or "MCP tool returned an error",
            )
        for key in ("content", "result", "output", "text"):
            if key in result:
                nested = classify_tool_result(
                    result[key],
                    fallback_to_string=fallback_to_string,
                )
                if nested.error:
                    return nested
        return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")

    if isinstance(result, list):
        for item in result:
            nested = classify_tool_result(
                item,
                fallback_to_string=fallback_to_string,
            )
            if nested.error:
                return nested
        return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")

    if isinstance(result, str):
        stripped = result.strip()
        if not stripped:
            return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")
        try:
            parsed = json.loads(stripped)
        except (TypeError, json.JSONDecodeError):
            if fallback_to_string:
                return ToolResultClassification(
                    status=ToolCallStatus.ERROR,
                    error=stripped,
                )
            return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")
        nested = classify_tool_result(
            parsed,
            fallback_to_string=fallback_to_string,
        )
        if nested.error:
            return nested
        if fallback_to_string:
            return ToolResultClassification(
                status=ToolCallStatus.ERROR,
                error=stripped,
            )
        return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")

    if hasattr(result, "model_dump"):
        return classify_tool_result(
            result.model_dump(by_alias=True, exclude_none=True),
            fallback_to_string=fallback_to_string,
        )

    if hasattr(result, "__dict__"):
        return classify_tool_result(
            vars(result),
            fallback_to_string=fallback_to_string,
        )

    if fallback_to_string:
        return ToolResultClassification(status=ToolCallStatus.ERROR, error=str(result))
    return ToolResultClassification(status=ToolCallStatus.SUCCESS, error="")


# ---------------------------------------------------------------------------
# Abstract executor
# ---------------------------------------------------------------------------


class InjectionDeliveryAmbiguous(Exception):
    """A live message may already have reached the harness, so it must not be resent.

    :meth:`Executor.enqueue_session_message` raises this when the harness's reply
    to a submission it may have accepted was lost.
    """


@dataclass(frozen=True)
class LiveMcpServerStatus:
    """One MCP server's connection as a running harness reports it.

    :param name: The harness's name for the server, e.g. ``"plugin:notes:notes"``.
    :param status: ``"connected"``, ``"failed"``, ``"needs-auth"``, ``"pending"``
        or ``"disabled"``.
    :param error: Why the server failed, when the harness says.
    :param scope: Where the server is configured, e.g. ``"user"`` or ``"managed"``.
    """

    name: str
    status: str
    error: str | None = None
    scope: str | None = None


class LiveMcpServerUnknown(LookupError):
    """The running harness reports no MCP server with the requested name."""


class LiveMcpHarnessNotRunning(RuntimeError):
    """The session has no running harness to ask about its MCP servers."""


class LiveMcpReconnectRefused(RuntimeError):
    """The harness answered a reconnect with its own reason; the message is safe to show."""


class Executor:
    """Abstract interface for LLM backends and agent harnesses.

    Subclass this and implement ``run_turn`` for each backend.
    """

    async def run_turn(
        self,
        messages: list[Message],  # noqa: ARG002 — abstract method signature; subclasses implement
        tools: list[ToolSpec],  # noqa: ARG002 — abstract method signature; subclasses implement
        system_prompt: str,  # noqa: ARG002 — abstract method signature; subclasses implement
        config: ExecutorConfig | None = None,  # noqa: ARG002 — abstract method signature; subclasses implement
    ) -> AsyncIterator[ExecutorEvent]:
        """
        Run one turn of the agent loop.

        Yields ExecutorEvent instances (TextChunk, ToolCallRequest, TurnComplete,
        or ExecutorError).
        """
        raise NotImplementedError
        # Make this an async generator
        yield  # pragma: no cover

    def supports_streaming(self) -> bool:
        return False

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        """Whether this executor executes tools inside its own agent loop.

        When True, the Session should NOT re-execute tools on ToolCallRequest.
        Instead it should pass through ToolCallRequest/ToolCallComplete from
        the executor as-is (they are informational events from the internal
        tool-call loop).
        """
        return False

    def replays_tool_history(self) -> bool:
        """Whether history handed to this executor keeps recorded tool calls and outputs.

        Off by default: an executor that renders history as prompt text would
        inline every tool output on each fresh session.
        """
        return False

    def max_context_tokens(self) -> int | None:
        return None

    async def close_session(self, session_key: str) -> None:  # noqa: ARG002 — default no-op; subclasses with per-session state override
        """
        Release resources associated with one Omnigent session.

        Executors that keep per-session state (for example persistent agent
        harness subprocesses or SDK clients) should override this.
        """
        return

    async def interrupt_session(self, session_key: str) -> bool:  # noqa: ARG002 — default no-op; subclasses override to support interruption
        """Ask the executor to interrupt a currently running turn, if supported."""
        return False

    async def interrupt_session_outcome(self, session_key: str) -> InterruptOutcome:
        """Report whether a confirmed stop interrupted a turn or found it finished."""
        if await self.interrupt_session(session_key):
            return InterruptOutcome.INTERRUPTED
        return InterruptOutcome.FAILED

    def interrupt_requires_confirmation(self) -> bool:
        """Whether an interrupt must fail unless the native harness confirms its stop."""
        return False

    def resumes_after_interrupt(self) -> bool:
        """Whether ``interrupt_session()`` keeps the native session for the next turn.

        The interrupted ``run_turn`` keeps yielding until the harness ends that turn,
        and the next turn sends the runner's interruption marker with its input.
        """
        return False

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:  # noqa: ARG002 — default no-op; subclasses override to support live queueing
        """Send a new user message to a live session without interrupting it, if supported.

        :raises InjectionDeliveryAmbiguous: The harness may have accepted the message.
        """
        return False

    def supports_live_message_queue(self) -> bool:
        """Whether ``enqueue_session_message()`` is expected to work during a running turn."""
        return False

    def supports_live_mcp_control(self) -> bool:
        """Whether ``live_mcp_statuses()`` and ``reconnect_live_mcp_server()`` are implemented."""
        return False

    async def live_mcp_statuses(self, session_key: str) -> list[LiveMcpServerStatus] | None:
        """Return the session's MCP connections, or ``None`` when its harness is not running.

        :raises TimeoutError: The harness did not answer in time.
        """
        raise NotImplementedError

    async def reconnect_live_mcp_server(self, session_key: str, name: str) -> None:
        """Ask the session's running harness to reconnect one MCP server.

        :raises LiveMcpHarnessNotRunning: The harness is not running.
        :raises LiveMcpServerUnknown: The harness reports no server named *name*.
        :raises LiveMcpReconnectRefused: The harness tried and gave its reason.
        :raises TimeoutError: The harness did not answer in time.
        """
        raise NotImplementedError

    def preserves_message_content_blocks(self) -> bool:
        """Whether fresh and queued input must retain original content block boundaries."""
        return False

    def preserves_empty_initiating_message(self) -> bool:
        """Whether an empty final user message must survive history filtering."""
        return False

    def supports_tool_boundary_interrupt(self) -> bool:
        """Whether queued user input can be applied by interrupting after a tool boundary."""
        return False

    def supports_stepwise_internal_turns(self) -> bool:
        """Whether the executor can pause and resume its own agent loop between turns."""
        return False

    def close_timeout(self) -> float:
        """Budget in seconds for background resource cleanup."""
        return 3.0

    async def close(self) -> None:
        """Release executor-wide resources.

        Session objects call ``close_session()``. Test fixtures or embedding
        applications can call ``close()`` when they are done with the executor
        itself.
        """
        return


# ---------------------------------------------------------------------------
# Mock executor for testing
# ---------------------------------------------------------------------------


class MockExecutor(Executor):
    """A mock executor that returns scripted responses.

    Usage::

        executor = MockExecutor()
        executor.enqueue_response("Hello!")
        executor.enqueue_tool_call("sql_query", {"query": "SELECT 1"})
        executor.enqueue_response("Done.")
    """

    def __init__(self) -> None:
        self._turns: list[list[ExecutorEvent]] = []

    def enqueue_response(self, text: str) -> None:
        """Add a simple text response turn."""
        self._turns.append([TurnComplete(response=text)])

    def enqueue_tool_call(
        self,
        tool_name: str,
        args: ToolArgs | None = None,
        follow_up_response: str | None = None,
    ) -> None:
        """Add a turn that calls a tool then gives a final response.

        :param tool_name: The tool the scripted LLM should invoke,
            e.g. ``"sql_query"``.
        :param args: Arguments the scripted LLM passes to the tool,
            e.g. ``{"query": "SELECT 1"}``. ``None`` is treated as
            ``{}``.
        :param follow_up_response: Optional assistant text to enqueue
            as the NEXT turn after the tool result comes back, e.g.
            ``"Found 3 rows."``. ``None`` (the default) means "don't
            schedule a follow-up turn" — the caller can enqueue
            additional turns explicitly.
        """
        events: list[ExecutorEvent] = [
            ToolCallRequest(name=tool_name, args=args or {}),
        ]
        # After the tool result is fed back, the executor will be called again;
        # we enqueue the follow-up as a separate turn.
        self._turns.append(events)
        if follow_up_response is not None:
            self._turns.append([TurnComplete(response=follow_up_response)])

    def enqueue_events(self, events: list[ExecutorEvent]) -> None:
        """Add a raw list of events as one turn."""
        self._turns.append(events)

    async def run_turn(
        self,
        messages: list[Message],  # noqa: ARG002 — MockExecutor ignores input; replays scripted turns
        tools: list[ToolSpec],  # noqa: ARG002 — MockExecutor ignores input; replays scripted turns
        system_prompt: str,  # noqa: ARG002 — MockExecutor ignores input; replays scripted turns
        config: ExecutorConfig | None = None,  # noqa: ARG002 — MockExecutor ignores input; replays scripted turns
    ) -> AsyncIterator[ExecutorEvent]:
        if not self._turns:
            yield TurnComplete(response="[MockExecutor: no more scripted turns]")
            return
        events = self._turns.pop(0)
        for event in events:
            yield event
