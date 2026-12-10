"""Conversation entities — conversation, items, and item data types."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.inner.native_attachments import (
    UNRESOLVED_ATTACHMENT_MARKER_PATTERN,
    reject_authored_framework_notices,
)
from omnigent.llms.adapters._content import redact_binary_payloads

# Attachment markers the native executors prepend to prompt text
# ("[Attached: /tmp/.../x.png]" from claude-native's _content_to_text,
# "[Attached file: /tmp/...]" from codex-native's _file_block_to_input_item,
# "[Attachment <name> could not be loaded]" from native_attachments'
# unresolved_attachment_marker).
# Those markers round-trip through the vendor transcript as user-message
# text, so without filtering them a session started with an image is
# titled by a temp-file path instead of what the user typed. Matched per
# line by synthesize_conversation_title; keep the Attached variants in
# sync with attachment_reference_line in omnigent/inner/native_attachments.py
# and omnigent/inner/codex_native_executor.py.
_ATTACHMENT_MARKER_RE = re.compile(
    rf"^(?:\[Attached(?: file)?: .+\]|{UNRESOLVED_ATTACHMENT_MARKER_PATTERN})$"
)

# Markers the web composer puts inline for "@"-tagged sessions and files, plus
# the one tool hint a tagged session adds. Keep in sync with
# sessionMentionMarker, SESSION_MENTION_HINT and readableSentText in
# web/src/lib/composerMentions.ts.
# The hint is only ever appended last; anywhere else it is the user's text.
# Patterns stay linear on hostile input: no group can rescan the rest of the
# message after an unclosed "[", and the hint is found with string search.
_SESSION_MENTION_HINT_PREFIX = "[Tagged sessions:"
_SESSION_MENTION_MARKER_RE = re.compile(
    r'\[Session: "([^"\]]*)" id=[A-Za-z0-9_:-]+ subagent=(?:yes|no)\]'
)
_INLINE_ATTACHED_RE = re.compile(r"\[Attached(?: file)?:([^\]\[]*)\]")
_ABSOLUTE_PATH_RE = re.compile(r"^(?:/|[A-Za-z]:[\\/]|\\\\)")


def _readable_attached(match: re.Match[str]) -> str:
    path = match.group(1).strip()
    # Absolute paths are materialized uploads, already shown as file blocks.
    return "" if not path or _ABSOLUTE_PATH_RE.match(path) else f"@{path}"


def _strip_session_mention_hint(text: str) -> str | None:
    """
    Return ``text`` without its trailing tool hint, or ``None`` when it has none.

    :param text: Message text, e.g. ``"Ask @x\n\n[Tagged sessions: read …]"``.
    :returns: The text before the hint, e.g. ``"Ask @x"``.
    """
    end = text.rstrip()
    start = end.rfind(_SESSION_MENTION_HINT_PREFIX)
    if start < 0 or end.find("]", start) != len(end) - 1:
        return None
    return end[:start].rstrip()


def humanize_mention_markers(text: str) -> str:
    """
    Rewrite composer mention markers in ``text`` as ``@name``, dropping the hint.

    :param text: Message text, e.g.
        ``'Ask [Session: "Fix CI" id=s1 subagent=no] about [Attached: a.py]'``.
    :returns: Readable text, e.g. ``"Ask @Fix CI about @a.py"``.
    """
    # The composer ends every session-tagging message with the hint, so session
    # markers in a message without it are the user's own text.
    without_hint = _strip_session_mention_hint(text)
    if without_hint is not None:
        text = _SESSION_MENTION_MARKER_RE.sub(lambda match: f"@{match.group(1)}", without_hint)
    return _INLINE_ATTACHED_RE.sub(_readable_attached, text)


# Generated titles stay compact by default, while explicit user formats and
# manually assigned titles have room for structured identifiers.
DEFAULT_GENERATED_TITLE_MAX_CHARS = 100
USER_SESSION_TITLE_MAX_CHARS = 200

# ── Conversation ──────────────────────────────────────


@dataclass
class Conversation:
    """
    A conversation grouping related turns.

    :param id: Unique conversation identifier,
        e.g. ``"conv_abc123"``.
    :param created_at: Unix epoch timestamp of creation.
    :param updated_at: Unix epoch timestamp of the last
        update (item append, title change, etc.).
    :param title: Optional user-assigned title. Phase 4 named
        sub-agents store ``"<type>:<name>"`` here so the partial
        unique index on ``(parent_conversation_id, title)`` can
        enforce uniqueness within a parent.
    :param kind: Conversation type. ``"default"`` for
        user-initiated, ``"sub_agent"`` for sub-agent
        execution conversations.
    :param parent_conversation_id: Phase 4 — for child
        sub-agent conversations, points at the owning parent
        conversation. ``None`` for top-level conversations.
    :param root_conversation_id: For child sub-agent
        conversations, the id of the root (top-level) conversation
        in the spawn tree. Equal to ``id`` for top-level
        conversations. Powers O(1) tree-scoped lookups so any
        agent in a tree can peek at any other by
        ``conversation_id`` without walking the parent chain.
    :param agent_id: Foreign key to the agent bound to this
        conversation at creation time. ``None`` only for legacy
        rows or callers that cannot bind a conversation.
    :param runner_id: Runner the conversation is pinned to (hard
        affinity per ``designs/RUNNER.md`` §5). ``None`` until
        the first dispatch claims a runner; thereafter every
        subsequent dispatch routes to this runner while it is
        online (or fails with ``runner_unavailable`` if not).
    :param host_id: Host that launched (or should launch) the
        runner for this session. Set when a session is created
        from the Web UI targeting a specific host. ``None`` for
        sessions started via ``omnigent run`` (the CLI
        orchestrates runner spawning directly). Used for
        retry-on-reconnect: if the server restarts before the
        runner connects, the server re-sends the launch request
        to this host.
    :param labels: Session-scoped guardrails labels persisted
        in ``conversation_labels``. Populated by
        :meth:`ConversationStore.get_conversation` via a JOIN;
        empty dict when no labels have been written yet. Labels
        survive conversation_items compaction by design
        (POLICIES.md §6.3) — the two tables are
        independent.
    :param session_state: Mutable per-conversation key/value
        store used by policy callables to accumulate state
        across turns (e.g. running counters, audit trails).
        Persisted as a JSON column on the ``conversations``
        table and loaded by the policy engine builder at
        workflow start. Empty dict when no state has been
        written yet.
    :param session_usage: Cumulative LLM token usage for the
        session. Shape: ``{"input_tokens": N, "output_tokens": M,
        "total_tokens": T, "total_cost_usd": C}`` plus an optional
        nested ``"by_model"`` sub-dict keyed by the raw harness model
        id, each holding the same per-bucket token keys (and
        ``total_cost_usd`` when that model's turns were priced), e.g.
        ``{"by_model": {"claude-sonnet-4-6": {"input_tokens": N, ...}}}``.
        Typed ``dict[str, Any]`` (not ``dict[str, float]``) to admit the
        nested ``by_model`` object. Persisted as a JSON column and
        loaded by the policy engine builder at workflow start. Empty
        dict when no LLM calls have been recorded yet.
    :param session_todos: Latest native Plan display snapshot, restored after
        Server restart without invoking the harness or replaying task work.
    :param reasoning_effort: Per-session reasoning-effort hint,
        e.g. ``"high"``. ``None`` means use the agent default.
        Set at session creation via ``POST /v1/sessions`` metadata
        and mutable thereafter via ``PATCH /v1/sessions/{id}``
        (alongside the runner-binding primitive of the Alpha
        runner-state design). Both paths validate the value against
        the supported set; invalid values fail with ``invalid_input``.
    :param reported_model: The model the harness last REPORTED the
        session is actually on, verbatim in the harness's own
        spelling, e.g. ``"claude-opus-4-8[1m]"``. Written only by
        harness reports (native ``external_model_change`` events or
        SDK terminal-response usage); never by user picks. The only
        model value UI surfaces display. ``None`` means no report has
        arrived yet.
    :param model_override: Per-session LLM model override — the user's
        REQUEST, e.g. ``"claude-opus-4-7"``. ``None`` means use the
        agent default from the spec's ``llm.model``. Mutable via
        ``PATCH /v1/sessions/{id}`` and the REPL's ``/model``
        command. Mirrors the persistence shape of
        ``reasoning_effort`` so the web UI and the TUI stay
        in sync — both read it from the session snapshot and
        write it through the same PATCH endpoint.
    :param cost_control_mode_override: Per-session cost-control
        switch: ``"on"`` activates the spec's configured cost-control
        mode, ``"off"`` disables cost control for this session, and
        ``None`` (unset) defers to the spec default. Set at session
        creation via ``POST /v1/sessions`` and mutable via
        ``PATCH /v1/sessions/{id}`` (the web "Cost Optimized"
        toggle). Read by the cost-control advisor pipeline at turn
        start; mirrors the persistence shape of ``model_override``.
    :param subagent_routing_override: Per-session subagent-routing
        switch, two-state: ``"on"`` routes native/SDK subagent spawns,
        and ``"off"`` or ``None`` (unset) both leave them on the parent's
        model. A session created on Smart Routing is stamped ``"on"`` by
        the create route, so unset reads as Default and inherits nothing.
        Mutable via ``PATCH /v1/sessions/{id}`` at any time; read per
        spawn by the route-subagent relay, so a change takes effect on
        the next spawn.
    :param harness_override: Per-session harness override for the
        bound agent's brain, e.g. ``"pi"`` or ``"openai-agents"``.
        ``None`` means use the harness declared in the agent spec
        (``executor.config.harness``). Set at session creation via
        ``POST /v1/sessions`` (the new-chat harness picker) and
        immutable thereafter — the runner spawns the harness on the
        first turn, so a later switch would orphan the running
        process. Only valid for ``executor.type: omnigent`` agents;
        the create route validates against ``OMNIGENT_HARNESSES``.
        Sub-agent sessions never *inherit* the parent brain's override,
        so e.g. polly's workers keep their declared harnesses when the
        brain is overridden. A sub-agent session MAY, however, carry its
        own create-time override when ``sys_session_send`` supplied an
        allowlisted ``args.harness`` (gated by the sub-agent spec's
        ``executor.config.allowed_harnesses``); that value is set on the
        child's own row, not inherited.
    :param share_workspace_files: Whether the owner opted into letting
        people with *view* (read-only) access browse the session's
        workspace files — the Files/Changes/GitHub-diff surfaces and the
        file contents behind them. ``False`` (the default) keeps those
        surfaces edit-only, so a plain read grant shares the conversation
        without exposing the workspace (which routinely holds secrets like
        ``.env`` / key files). Set from the share dialog (manage-gated) via
        ``PATCH /v1/sessions/{id}``; never widens absolute-path browsing,
        which stays owner-only. See ``designs/SESSIONS_AUTH.md``.
    :param sub_agent_name: For sub-agent sessions (``kind="sub_agent"``),
        the sub-agent type name within the parent's spec tree,
        e.g. ``"summarizer"``. The runner uses this to resolve the
        sub-agent's :class:`AgentSpec` from the parent's
        ``sub_agents`` list instead of using the parent's spec
        directly. ``None`` for top-level sessions. Replaces
        ``task.agent_name`` from the removed task store
        (RUNNER_SUBAGENT_DISPATCH.md).
    :param external_session_id: Runtime-native session id this
        conversation wraps, e.g. Claude Code's session uuid for
        ``omnigent claude`` sessions. ``None`` for regular
        AP-only conversations. Populated by the wrapper bridge
        from the underlying runtime and used by ``--resume`` to
        recover the external session's prior transcript on a
        fresh runner. Generic across runtimes — at most one
        external session per conversation.
    :param terminal_launch_args: Pass-through CLI args for a native
        terminal wrapper (claude / codex), e.g.
        ``["--dangerously-skip-permissions"]``. ``None`` for
        non-native sessions, or a native session launched with no
        extra args. Set at session create (so the runner has them
        before it boots) and updated on resume via
        ``PATCH /v1/sessions/{id}`` (last-write-wins). The runner
        reconstructs the terminal launch command from these plus the
        harness binary; the command and all bridge / Omnigent / auth wiring
        stay runner-owned and are never stored here. A flat list (not
        a dict) is deliberate — there is no key for a user to smuggle
        internal wiring through. See
        designs/NATIVE_RUNNER_SERVER_LAUNCH.md.
    :param workspace: Absolute path on disk where the runner cd's,
        e.g. ``"/Users/corey/universe/src/foo"``. Required when
        ``host_id`` is set (enforced by a check constraint at the
        DB layer); optional for CLI-launched sessions that record
        their starting cwd for display. Stored as the canonicalized
        realpath returned by ``host.stat`` at session-create time;
        symlinks are pre-resolved so the agent's ``os_env.cwd``
        boundary check cannot be smuggled past. Immutable after
        creation — see designs/SESSION_WORKSPACE_SELECTION.md. When
        a git worktree was created for the session, this is the
        worktree directory path rather than the picked source repo.
    :param git_branch: Git branch checked out in the session's
        worktree, e.g. ``"feature/login"``. Set only when the
        session was created with a server-created git worktree (the
        ``git`` block of ``POST /v1/sessions``); ``None`` otherwise.
        ``git_branch IS NOT NULL`` is the gate for offering worktree
        cleanup on session delete. See
        designs/SESSION_GIT_WORKTREE.md.
    :param archived: Whether the session is archived. Archived
        sessions are hidden from the default ``GET /v1/sessions``
        listing (and the sidebar), surfacing only when the caller
        passes ``include_archived=True``. ``False`` for normal
        sessions; toggled via ``PATCH /v1/sessions/{id}``.
    :param project_id: The first-class project this session is filed
        under, or ``None`` if unfiled. Owner-private membership; see
        ``designs/PROJECTS_PRD.md``.
    :param side_chat_parent_id: The session whose Workspace rail lists this
        one as a side chat, or ``None`` when it is not a listed side chat.
    :param family_id: Stable sibling-family identity, or ``None`` for a standalone
        session. Membership does not confer execution parentage or access.
    :param search_snippet: Transient, list-only excerpt of the chat
        content that matched a ``search_query`` — set by
        ``list_conversations`` whenever the query hit an item's body (even
        if the title also matched), so the search UI can show *where* the
        session matched. Never persisted (not a DB column) and ``None`` on
        every non-search read path and title-only matches.
    """

    id: str
    created_at: int
    updated_at: int
    root_conversation_id: str
    title: str | None = None
    kind: str = "default"
    parent_conversation_id: str | None = None
    agent_id: str | None = None
    runner_id: str | None = None
    host_id: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    session_state: dict[str, Any] = field(default_factory=dict)
    session_usage: dict[str, Any] = field(default_factory=dict)
    session_todos: list[dict[str, Any]] = field(default_factory=list)
    reasoning_effort: str | None = None
    model_override: str | None = None
    inference_snapshot: dict[str, Any] | None = None
    reported_model: str | None = None
    cost_control_mode_override: str | None = None
    subagent_routing_override: str | None = None
    harness_override: str | None = None
    share_workspace_files: bool = False
    sub_agent_name: str | None = None
    task_summary: str | None = None
    external_session_id: str | None = None
    terminal_launch_args: list[str] | None = None
    workspace: str | None = None
    git_branch: str | None = None
    archived: bool = False
    # Live-state fields written by the replica holding the runner tunnel
    # so any replica's session list can serve them. ``live_status`` is the
    # last relay-observed turn status ("idle"/"running"/"waiting"/"failed",
    # None = never reported); ``pending_elicitation_count`` is the
    # outstanding approval-prompt count (None = never written);
    # ``runner_last_seen`` is the runner tunnel's last heartbeat (epoch
    # seconds, None = no live stamp) — carried on the row so a session list
    # can judge runner liveness without a second connectivity query;
    # ``background_work_running`` is whether a background shell outlives the
    # ended turn (None = never written); ``blocked_on`` is why a running
    # session's agent is parked on a terminal prompt (None = not parked).
    live_status: str | None = None
    pending_elicitation_count: int | None = None
    runner_last_seen: int | None = None
    # Store snapshot used to fence recovery against concurrently accepted input.
    next_position: int | None = None
    background_work_running: bool | None = None
    blocked_on: str | None = None
    project_id: str | None = None
    side_chat_parent_id: str | None = None
    family_id: str | None = None
    # Transient: populated only by list_conversations on a content search;
    # never read from or written to the DB.
    search_snippet: str | None = None


# ── Conversation item data types ───────────────────────


class StartupInputOptions(BaseModel):
    """Request options retained only while a startup input awaits delivery."""

    model_override: str | None = None
    tools: list[dict[str, Any]] | None = None
    background_titles_enabled: bool = False
    scheduled_run: ScheduledRunLogContext | None = None
    #: What sent the input without anyone typing it, e.g. ``"ticket_update"``.
    automatic: str | None = None
    #: Server-only cap retained with a forwarded input, never copied from client options.
    factory_level_cap: SkipJsonSchema[int | None] = None


# Longest message phase or origin label kept, e.g. Codex ``"partial_answer"``.
_MAX_MESSAGE_LABEL_LENGTH = 64

# Origin the server stamps on user messages a runner posts (e.g. sub-agent wake
# notices). Only runner posts may carry it; the events route refuses it otherwise.
RUNTIME_MESSAGE_ORIGIN = "runtime"


def without_runtime_origin(data: Any) -> Any:
    """Drop the server-only runtime origin from client-supplied item data.

    Paths that replay transcripts (imports, seeded items, transcript mirrors)
    strip it rather than refusing it, so exported sessions still import.
    """
    if isinstance(data, Mapping) and data.get("origin") == RUNTIME_MESSAGE_ORIGIN:
        return {key: value for key, value in data.items() if key != "origin"}
    return data


def message_label(label: object) -> str | None:
    """
    Return a message phase or origin label, or ``None`` for a malformed one.

    :param label: The candidate label, e.g. ``"loop"``.
    :returns: *label* when it is a non-empty string within the length bound.
    """
    if isinstance(label, str) and 0 < len(label) <= _MAX_MESSAGE_LABEL_LENGTH:
        return label
    return None


class MessageData(BaseModel):
    """
    Data for a message item (user or assistant).

    :param role: ``"user"`` or ``"assistant"``.
    :param content: Heterogeneous content blocks, e.g.
        ``[{"type": "input_text", "text": "Hello"}]``.
    :param agent: Agent name (required for assistant messages,
        absent for user). Serialized as ``"model"`` in JSON.
    :param is_meta: ``True`` for durable context that must be
        replayed to agents but hidden from user-facing transcripts,
        e.g. injected skill instructions. Defaults to ``False``
        and is omitted from serialized payloads in that case.
    :param interrupted: ``True`` when an assistant message is a
        durable partial response from an interrupted external-native
        turn, e.g. Codex ``turn/completed`` with status
        ``"interrupted"``. Defaults to ``False`` and is omitted from
        serialized payloads in that case.
    :param stream_message_id: Native live-preview stream finalized by
        this assistant message. Persisted so reconnect snapshots can
        suppress delayed preview chunks after the authoritative item.
    :param user_authored: Originated from an explicit user action; may be
        server-expanded, e.g. skill instructions. Independent of ``is_meta``;
        client-settable by convention, not a trust signal. Also exempts the
        message from legacy markup cleanup on import.
    :param origin: What sent a user message no human typed, e.g. ``"loop"`` for
        a recurring prompt. Client-settable presentation and acknowledgement
        metadata, never an authorization signal; ``None`` for ordinary input.
    :param subagent_return_id: Native task id of an explicitly completed child.
    :param phase: Assistant-only harness label for the message, e.g. Codex
        ``"commentary"`` (progress), ``"partial_answer"`` or ``"final_answer"``.
        Stored as given so clients can act on values added later; ``None``
        when unset, not a string, or longer than 64 characters.
    """

    role: Literal["user", "assistant"]
    # Heterogeneous content blocks (input_text, output_text, input_image, etc.)
    content: list[dict[str, Any]]
    agent: str | None = Field(default=None, serialization_alias="model")
    is_meta: bool = Field(default=False, exclude_if=lambda value: value is False)
    user_authored: bool = Field(default=False, exclude_if=lambda value: value is False)
    origin: str | None = Field(default=None, exclude_if=lambda value: value is None)
    subagent_return_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    interrupted: bool = Field(default=False, exclude_if=lambda value: value is False)
    stream_message_id: str | None = None
    phase: str | None = Field(default=None, exclude_if=lambda value: value is None)
    startup_options: StartupInputOptions | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("content")
    @classmethod
    def reject_framework_blocks(cls, content: list[dict[str, Any]]) -> list[dict[str, Any]]:
        reject_authored_framework_notices(content)
        return content

    @field_validator("phase", "origin", mode="before")
    @classmethod
    def drop_malformed_label(cls, label: object) -> str | None:
        """Read a malformed phase or origin as unset rather than rejecting the message."""
        return message_label(label)

    @model_validator(mode="after")
    def check_agent_for_assistant(self) -> MessageData:
        """
        Validate that assistant messages have an agent and user
        messages do not.

        :returns: The validated instance.
        :raises ValueError: If an assistant message is missing
            ``agent`` or a user message carries ``phase``.
        """
        if self.role == "assistant" and self.agent is None:
            raise ValueError("assistant messages require 'agent'")
        if self.role == "user" and self.phase is not None:
            raise ValueError("user messages cannot carry 'phase'")
        return self


def external_item_id(session_id: str, source_id: str) -> str:
    """
    Stable item id for an external item a harness forwarded with ``source_id``.

    :param session_id: The session, e.g. ``"conv_abc123"``.
    :param source_id: The harness's own record id, e.g. a transcript uuid.
    :returns: A hex uuid5, so a re-forwarded item maps to the same id.
    """
    return uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent-external-item:{session_id}:{source_id}").hex


def synthesize_conversation_title(
    content: list[dict[str, Any]],
    *,
    limit: int = 60,
) -> str | None:
    """
    Derive a one-line conversation title from message content blocks.

    Non-text blocks (``input_image``, ``input_file``) are skipped, and
    lines matching the native executors' attachment path markers
    (:data:`_ATTACHMENT_MARKER_RE`) are dropped so temp-file paths never
    leak into the title, and inline composer mention markers read as
    ``@name`` (:func:`humanize_mention_markers`).

    :param content: Message content blocks, e.g.
        ``[{"type": "input_text", "text": "Hello"}]``.
    :param limit: Max chars before truncating with an ellipsis.
    :returns: Collapsed/truncated title, or ``None`` when no
        usable text is present.
    """
    parts: list[str] = []
    for block in content:
        if block.get("type") == "input_text":
            text = block.get("text")
            if isinstance(text, str):
                # Mentions read as "@name" first (absolute upload paths drop out),
                # so only leftover upload notices are filtered as whole lines.
                kept_lines = [
                    line
                    for line in humanize_mention_markers(text).splitlines()
                    if not _ATTACHMENT_MARKER_RE.match(line.strip())
                ]
                parts.append("\n".join(kept_lines))
    collapsed = " ".join(" ".join(parts).split())
    if not collapsed:
        return None
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


class FunctionCallData(BaseModel):
    """
    Data for a function_call item.

    :param agent: Agent name. Serialized as ``"model"`` in JSON.
    :param name: Tool function name, e.g. ``"search.web"``.
    :param arguments: JSON-encoded arguments string.
    :param call_id: Unique call identifier from the LLM,
        e.g. ``"call_abc123"``.
    :param namespace: Tool namespace the model emitted the call under,
        e.g. ``"container"``. ``None`` for the default namespace. Harnesses
        that replay history must round-trip it with the call.
    """

    agent: str = Field(serialization_alias="model")
    name: str
    arguments: str
    call_id: str
    namespace: str | None = Field(default=None, exclude_if=lambda value: value is None)


class FunctionCallOutputData(BaseModel):
    """
    Data for a function_call_output item.

    :param call_id: The call_id this output corresponds to,
        e.g. ``"call_abc123"``.
    :param output: The tool's string result.
    :param subagent_return_id: Native task id of an explicitly completed child.
    """

    call_id: str
    output: str
    subagent_return_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ErrorData(BaseModel):
    """
    Data for a persisted error banner item.

    These items mirror ``response.error`` events so clients can render
    the same error banner after reconnect / refresh. They are listed in
    :data:`NON_CONTENT_ITEM_TYPES` because they are operator-visible
    transcript metadata, not content the next agent turn should receive.

    :param source: Error source, e.g. ``"execution"``.
    :param code: Stable error classifier, e.g.
        ``"native_terminal_start_failed"``.
    :param message: Human-readable error message, e.g.
        ``"Native Codex requires the 'codex' CLI on PATH."``.
    :param level: Rendering level. ``"info"`` renders the banner as a neutral
        notice (e.g. codex started a fresh thread) rather than a failure;
        ``None`` / ``"error"`` is the destructive default and is omitted from
        the wire so existing error items are unchanged.
    :param title: Optional short headline naming the failure, e.g. ``"Codex can't
        start until you sign in to Databricks"``. Kept so the card reads the
        same after a reload as it did live.
    :param cause: Optional one or two sentences explaining why it failed.
    :param remediation: Optional concrete next step, e.g. the sign-in link
        and code; the card offers it as an action.
    """

    source: Literal["llm", "execution", "tool", "harness"]
    code: str
    message: str
    level: Literal["error", "info"] | None = None
    title: str | None = None
    cause: str | None = None
    remediation: str | None = None

    @field_validator("code", "message")
    @classmethod
    def require_non_empty_text(cls, value: str) -> str:
        """
        Validate that required error text is present.

        :param value: Error code or message value, e.g.
            ``"native_terminal_start_failed"``.
        :returns: The stripped non-empty value.
        :raises ValueError: If the value is empty or whitespace-only.
        """
        stripped = value.strip()
        if not stripped:
            raise ValueError("error code and message must be non-empty")
        return stripped


class ReasoningData(BaseModel):
    """
    Data for a reasoning item.

    :param agent: Agent name. Serialized as ``"model"`` in JSON.
    :param summary: Summary text blocks,
        e.g. ``[{"type": "summary_text", "text": "..."}]``.
    :param content: Raw reasoning content blocks, or ``None`` if
        redacted.
    :param encrypted_content: Encrypted reasoning content, or
        ``None``.
    """

    agent: str = Field(serialization_alias="model")
    # Summary text blocks, e.g. [{"type": "summary_text", "text": "..."}]
    summary: list[dict[str, str]]
    # Raw reasoning content blocks; nullable (may be redacted).
    content: list[dict[str, str]] | None = None
    encrypted_content: str | None = None


# Tail of the marker a compaction snapshot writes over a dropped binary payload.
_OMITTED_PAYLOAD_SUFFIX = " content omitted from the compaction snapshot]"


def _binary_payload_omitted(media_type: str, _payload_length: int) -> str:
    """
    Build the marker written over a dropped compaction-snapshot payload.

    The payload length is deliberately unused: a compaction row is
    re-validated on every read, so a length would describe the previous
    marker on the second pass and the strip would stop being idempotent.

    :param media_type: The block's declared media type, if any.
    :param _payload_length: Unused.
    :returns: The replacement text.
    """
    return f"[{media_type or 'binary'}{_OMITTED_PAYLOAD_SUFFIX}"


def is_omitted_binary_payload(value: object) -> bool:
    """
    Whether *value* is the marker a compaction snapshot stores over a binary payload.

    :param value: A block's payload field, e.g. ``source.data`` or ``image_url``.
    :returns: ``True`` for a marker written by the snapshot strip.
    """
    return (
        isinstance(value, str)
        and value.startswith("[")
        and value.endswith(_OMITTED_PAYLOAD_SUFFIX)
    )


# User turn the runner replays before a summary-only compaction's summary.
COMPACTION_SUMMARY_REPLAY_PROMPT = (
    "[Automatically generated summary of prior conversation context.]\n\n"
    "Please provide a summary of our conversation so far."
)


class CompactionData(BaseModel):
    """
    Data payload for a compaction summary item.

    Stored as a conversation item of ``type="compaction"``.
    The summary covers all items from the start of the
    conversation (or the previous compaction item) through
    the item identified by ``last_item_id``.

    :param summary: The LLM-generated summary text covering
        all conversation items up through ``last_item_id``,
        e.g. ``"User asked to analyze a dataset. Agent loaded
        data.csv and computed statistics."``.
    :param last_item_id: The item ID (inclusive) of the last
        conversation item covered by this summary, e.g.
        ``"msg_abc123"``. Items at positions <= this item are
        summarized and do not need to be loaded for prompt
        construction.
    :param model: The model used to generate the summary,
        e.g. ``"openai/gpt-4o"``.
    :param token_count: Approximate token count of the summary
        text, for budget tracking, e.g. ``342``.
    :param window_id: Opaque vendor compaction-window identifier. Current
        Codex writes a UUID string to ``payload.window_id`` on its
        ``type == "compacted"`` rollout JSONL record; older Codex rollouts
        used integer counters there.
    """

    summary: str
    last_item_id: str
    model: str | None = None
    token_count: int
    compacted_messages: list[dict[str, Any]] | None = None
    window_id: int | str | None = None

    @field_validator("compacted_messages")
    @classmethod
    def strip_binary_payloads(
        cls,
        value: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]] | None:
        """
        Drop base64 payloads from the compaction snapshot.

        Every harness builds the snapshot by copying its vendor transcript
        verbatim, so a single screenshot turns one compaction item into
        megabytes of base64 that is stored forever and re-read on every
        session load. Stripping here rather than in each forwarder covers
        every producer through one seam. Only newly written rows shrink —
        a row already on disk keeps its size, and validation runs on the
        way out, not back into the store.

        :param value: The compacted message list, or ``None``.
        :returns: The list with binary payloads replaced by a marker,
            or ``None`` unchanged.
        """
        reject_authored_framework_notices(value)
        return redact_binary_payloads(value, _binary_payload_omitted)


class NativeToolData(BaseModel):
    """
    A provider-native tool output item (e.g. ``web_search_call``).

    These are executed server-side by the LLM provider and returned
    as opaque dicts. Agent-plane persists and replays them so the
    LLM sees its own tool results on subsequent iterations.

    :param item: The raw dict from the Responses API output, e.g.
        ``{"type": "web_search_call", "id": "ws_abc",
        "status": "completed", "action": {...}}``.
    """

    item: dict[str, Any]

    @field_validator("item")
    @classmethod
    def reject_framework_blocks(cls, item: dict[str, Any]) -> dict[str, Any]:
        """Replayed as-is, so it can't carry the notice blocks only the server writes."""
        reject_authored_framework_notices(item)
        return item


class ResourceEventData(BaseModel):
    """Data payload for a persisted resource lifecycle event.

    These items are written to the conversation store when a
    session resource is created or deleted, so reconnecting
    clients can discover resource history without replaying the
    live SSE stream.  The agent loop filters them out of the
    LLM's message context (they are metadata, not conversation
    content).

    :param event_type: The SSE event type literal, e.g.
        ``"session.resource.created"`` or
        ``"session.resource.deleted"``.
    :param resource_id: Opaque id of the affected resource,
        e.g. ``"terminal_bash_s1"`` or ``"file_abc123"``.
    :param resource_type: Kind of resource, e.g.
        ``"terminal"``, ``"file"``, ``"environment"``.
    :param resource: Full resource object dict for ``created``
        events. ``None`` for ``deleted`` events.
    """

    event_type: str
    resource_id: str
    resource_type: str
    resource: dict[str, Any] | None = None


class TerminalCommandSubmission(BaseModel):
    """Server-owned identity of the web submission consumed by a shell input."""

    pending_id: str | None = None
    stable_id: str | None = None


class TerminalCommandData(BaseModel):
    """
    Data payload for a runner-side terminal command (``!cmd``) observed
    in a harness transcript (today: Claude Code's embedded TUI).

    Listed in :data:`NON_CONTENT_ITEM_TYPES` so the agent loop never
    injects this as phantom content into the LLM's message history.

    Claude Code writes two sibling transcript records per ``!cmd``
    invocation: one ``<bash-input>`` record and one combined
    ``<bash-stdout>``/``<bash-stderr>`` record. Each maps to one
    ``terminal_command`` item with ``kind="input"`` or
    ``kind="output"`` respectively.

    :param kind: ``"input"`` for the command text, ``"output"`` for
        the combined stdout/stderr result.
    :param input: The raw command string, e.g. ``"pwd"``. Present when
        ``kind="input"``, ``None`` otherwise.
    :param stdout: Captured stdout text. Present when ``kind="output"``,
        ``None`` otherwise.
    :param stderr: Captured stderr text. Present when ``kind="output"``,
        ``None`` otherwise.
    """

    # None is legacy; an empty identity explicitly consumed no web submission.
    submission: TerminalCommandSubmission | None = None
    kind: Literal["input", "output"]
    input: str | None = None
    stdout: str | None = None
    stderr: str | None = None


class RoutingDecisionData(BaseModel):
    """
    Data payload for an intelligent model-router decision item.

    Emitted by the server-side smart routing path at the START of an
    advised turn and persisted
    as a display-only transcript item so the model the router chose shows
    in the conversation flow the moment the turn begins. Listed in
    :data:`NON_CONTENT_ITEM_TYPES` so the agent loop's history filter
    skips it — the brain never sees (or answers) its own router note. The
    runner's harness-input builder also drops every non
    message/function_call type, a second guarantee it stays out of the
    model's context.

    :param model: The concrete brain model the router chose, e.g.
        ``"databricks-claude-opus-4-8"``.
    :param applied: ``True`` when the brain actually ran on
        :attr:`model` this turn (optimize mode, no user pin); ``False``
        when the router only WOULD have picked it (advise/shadow mode, or
        a user model pin won) — the UI renders "would have picked".
    :param rationale: The router's one-line explanation, shown as muted
        secondary text, e.g. ``"Multi-file refactor needs deep
        reasoning."``.
    :param harness: Harness the decision applies to, e.g.
        ``"claude-native"`` or ``"codex"``. ``None`` when the decision
        picked a model only (no harness dimension).
    :param scope: What the decision governs — ``"session"`` (auto-harness
        session routing), ``"turn"`` (per-turn routing), ``"child_session"``
        (an Omnigent-spawned sub-agent) or ``"native_subagent"`` (a Task /
        ``spawn_agent`` spawn routed inside the harness). Defaults to
        ``"turn"`` so rows persisted before this field deserialize.
    :param decision_id: Router decision identifier, e.g.
        ``"3f1c…"``. Correlates the transcript item with the routing
        telemetry event and the child-sessions API row. ``None`` for
        decisions made before decision ids existed.
    :param raw_model: The router-vocabulary pick before resolution to a
        servable catalog id, e.g. ``"gpt-5-6-sol"``. ``None`` when the
        pick needed no resolution.
    :param attempted_override: Model the spawning agent asked for and the
        router overrode, e.g. ``"databricks-gpt-5-5"`` — an LLM-supplied
        ``args.model`` on a child session, or a native spawn's own
        ``requested_model``. ``None`` when nothing was asked for, or when
        the router's pick names the same arm as the ask.
    :param router_source: Which router produced the decision —
        ``"databricks-aigw"`` for the external AI-Gateway ``task_v1``
        service, ``"oss-llm"`` for the built-in judge. Deliberately a
        plain ``str`` rather than a ``Literal``: a source added later
        must still round-trip through stored rows and the wire instead
        of failing validation. ``None`` on rows written before the
        field existed.
    :param task_description: Human label of the task/spawn this decision
        governed, e.g. ``"Research auth flows"`` — what ties a fan-out's
        decision to its sub-agent when every spawn shares one
        :attr:`agent` type. ``None`` when the spawn carried none, and on
        rows written before the field existed.
    """

    model: str
    applied: bool
    rationale: str
    #: Sub-agent name when this decision was made for a child session and the
    #: item is being mirrored into the parent's transcript, e.g. ``"claude_code"``.
    #: ``None`` for session-local routing decisions (the usual case).
    agent: str | None = None
    harness: str | None = None
    scope: Literal["session", "turn", "child_session", "native_subagent"] = "turn"
    decision_id: str | None = None
    raw_model: str | None = None
    attempted_override: str | None = None
    router_source: str | None = None
    task_description: str | None = None

    @field_validator("model")
    @classmethod
    def require_non_empty_model(cls, value: str) -> str:
        """
        Validate that the router named a non-empty model.

        :param value: The chosen model id, e.g.
            ``"databricks-claude-opus-4-8"``.
        :returns: The stripped non-empty model id.
        :raises ValueError: If the model id is empty or whitespace-only —
            a routing decision with no model is meaningless to render.
        """
        stripped = value.strip()
        if not stripped:
            raise ValueError("routing_decision model must be non-empty")
        return stripped


class SlashCommandData(BaseModel):
    """
    Data payload for a slash-command invocation observed in a
    harness transcript (today: Claude Code's embedded TUI).

    Listed in :data:`NON_CONTENT_ITEM_TYPES` so the agent loop's
    history filter skips it — a downstream LLM never sees this as a
    phantom tool call. Field names mirror ``function_call`` so the
    web renderer can reuse the tool-card layout.

    :param agent: Harness/agent name, e.g. ``"claude-native-ui"``.
        Serialized as ``"model"`` for parity with other items.
    :param kind: ``"skill"`` for plugin/Skill invocations,
        ``"command"`` for surfaced CLI built-ins (``/effort``,
        ``/clear``, ``/compact``, ``/model``, ``/ultrareview``).
        The web renderer uses this to pick the prefix label and
        icon. Defaults to ``"skill"`` so persisted items predating
        this field deserialize without backfill.
    :param name: Command name with leading ``/`` stripped, e.g.
        ``"dev-productivity:simplify"``.
    :param arguments: Raw ``<command-args>`` text. Empty when none.
    :param output: ``<local-command-stdout>`` text when present,
        else ``None`` (the common case — Skills act via the next
        assistant turn, not stdout).
    """

    agent: str = Field(serialization_alias="model")
    kind: Literal["skill", "command"] = "skill"
    name: str
    arguments: str
    output: str | None = None
    startup_options: StartupInputOptions | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


ItemData = (
    MessageData
    | FunctionCallData
    | FunctionCallOutputData
    | ErrorData
    | ReasoningData
    | CompactionData
    | NativeToolData
    | ResourceEventData
    | RoutingDecisionData
    | SlashCommandData
    | TerminalCommandData
)

ITEM_TYPE_TO_DATA_CLS: dict[str, type[BaseModel]] = {
    "message": MessageData,
    "function_call": FunctionCallData,
    "function_call_output": FunctionCallOutputData,
    "error": ErrorData,
    "reasoning": ReasoningData,
    "compaction": CompactionData,
    "native_tool": NativeToolData,
    "resource_event": ResourceEventData,
    "routing_decision": RoutingDecisionData,
    "slash_command": SlashCommandData,
    "terminal_command": TerminalCommandData,
}

# Item types that are metadata / lifecycle events — not content
# the agent loop should include in the LLM's message context.
# Used by _sync_history and _load_initial_history to filter.
NON_CONTENT_ITEM_TYPES: frozenset[str] = frozenset(
    {
        "compaction",
        "error",
        "resource_event",
        "routing_decision",
        "slash_command",
        "terminal_command",
    }
)


def parse_item_data(item_type: str, raw: dict[str, Any]) -> ItemData:
    """
    Parse a raw dict into the appropriate ItemData model.

    Used by store implementations when deserializing from DB.

    :param item_type: The item type string, e.g. ``"message"``,
        ``"function_call"``.
    :param raw: The raw dict from the DB ``data`` column.
    :returns: A validated ItemData instance.
    :raises ValueError: If ``item_type`` is unknown.
    """
    cls = ITEM_TYPE_TO_DATA_CLS.get(item_type)
    if cls is None:
        raise ValueError(f"unknown item type: {item_type!r}")
    return cls(**raw)  # type: ignore[return-value]


def _validate_type_matches_data(item_type: str, data: ItemData) -> None:
    """
    Validate that ``data`` is the correct model for ``item_type``.

    :param item_type: The declared type string, e.g. ``"message"``.
    :param data: The data model instance to validate.
    :raises ValueError: If ``item_type`` is unknown or ``data`` is
        the wrong model.
    """
    expected = ITEM_TYPE_TO_DATA_CLS.get(item_type)
    if expected is None:
        raise ValueError(f"unknown item type: {item_type!r}")
    if not isinstance(data, expected):
        raise ValueError(
            f"item type {item_type!r} requires {expected.__name__}, got {type(data).__name__}"
        )


# ── Stored item data → API fields, without the data model ──
#
# Each mapper returns what ``model(**raw).model_dump(exclude_none=True, by_alias=True)``
# would, in field order, or ``None`` whenever the model would coerce, normalize or
# reject *raw*: only values of the exact JSON type a field declares pass, and every
# other shape is left to the model. ``tests/entities/test_stored_item_api_fields.py``
# pins each mapped model's fields and validators.


def _optional_str(raw: dict[str, Any], key: str) -> tuple[bool, str | None]:
    """``(valid, value)`` for an optional ``str | None`` field of *raw*."""
    value = raw.get(key)
    return value is None or type(value) is str, value


def _text_blocks(value: object) -> bool:
    """Whether *value* validates as ``list[dict[str, str]]`` unchanged."""
    return type(value) is list and all(
        type(block) is dict and all(type(text) is str for text in block.values())
        for block in value
    )


def _message_api_fields(raw: dict[str, Any]) -> dict[str, Any] | None:
    role, content, agent = raw.get("role"), raw.get("content"), raw.get("agent")
    if type(role) is not str or role not in ("user", "assistant"):
        return None
    if type(content) is not list or any(type(block) is not dict for block in content):
        return None
    if (agent is None and role == "assistant") or (agent is not None and type(agent) is not str):
        return None
    if raw.get("startup_options") is not None:
        return None
    try:
        reject_authored_framework_notices(content)
    except ValueError:
        return None
    fields: dict[str, Any] = {"role": role, "content": content}
    if agent is not None:
        fields["model"] = agent
    for flag in ("is_meta", "user_authored"):
        value = raw.get(flag, False)
        if type(value) is not bool:
            return None
        if value:
            fields[flag] = True
    origin = message_label(raw.get("origin"))
    if origin is not None:
        fields["origin"] = origin
    valid, subagent_return_id = _optional_str(raw, "subagent_return_id")
    if not valid:
        return None
    if subagent_return_id is not None:
        fields["subagent_return_id"] = subagent_return_id
    interrupted = raw.get("interrupted", False)
    if type(interrupted) is not bool:
        return None
    if interrupted:
        fields["interrupted"] = True
    valid, stream_message_id = _optional_str(raw, "stream_message_id")
    if not valid:
        return None
    if stream_message_id is not None:
        fields["stream_message_id"] = stream_message_id
    phase = message_label(raw.get("phase"))
    if phase is not None:
        if role == "user":
            return None
        fields["phase"] = phase
    return fields


def _function_call_api_fields(raw: dict[str, Any]) -> dict[str, Any] | None:
    agent, name = raw.get("agent"), raw.get("name")
    arguments, call_id = raw.get("arguments"), raw.get("call_id")
    if (
        type(agent) is not str
        or type(name) is not str
        or type(arguments) is not str
        or type(call_id) is not str
    ):
        return None
    fields: dict[str, Any] = {
        "model": agent,
        "name": name,
        "arguments": arguments,
        "call_id": call_id,
    }
    valid, namespace = _optional_str(raw, "namespace")
    if not valid:
        return None
    if namespace is not None:
        fields["namespace"] = namespace
    return fields


def _function_call_output_api_fields(raw: dict[str, Any]) -> dict[str, Any] | None:
    call_id, output = raw.get("call_id"), raw.get("output")
    if type(call_id) is not str or type(output) is not str:
        return None
    fields: dict[str, Any] = {"call_id": call_id, "output": output}
    valid, subagent_return_id = _optional_str(raw, "subagent_return_id")
    if not valid:
        return None
    if subagent_return_id is not None:
        fields["subagent_return_id"] = subagent_return_id
    return fields


def _reasoning_api_fields(raw: dict[str, Any]) -> dict[str, Any] | None:
    agent, summary, content = raw.get("agent"), raw.get("summary"), raw.get("content")
    if type(agent) is not str or not _text_blocks(summary):
        return None
    if content is not None and not _text_blocks(content):
        return None
    fields: dict[str, Any] = {"model": agent, "summary": summary}
    if content is not None:
        fields["content"] = content
    valid, encrypted_content = _optional_str(raw, "encrypted_content")
    if not valid:
        return None
    if encrypted_content is not None:
        fields["encrypted_content"] = encrypted_content
    return fields


_STORED_API_FIELD_MAPPERS = {
    "message": _message_api_fields,
    "function_call": _function_call_api_fields,
    "function_call_output": _function_call_output_api_fields,
    "reasoning": _reasoning_api_fields,
}


def stored_item_api_fields(item_type: str, data_json: str) -> dict[str, Any] | None:
    """
    Map an item's stored ``data`` JSON to the type-specific fields of its API dict.

    Equals the data fields :meth:`ConversationItem.to_api_dict` emits for
    ``parse_item_data(item_type, json.loads(data_json))``, without building the
    model. Covers the high-volume transcript types; for anything else it returns
    ``None`` and the caller builds the model, which keeps every coercion,
    normalization and validation error.

    :param item_type: The item type name, e.g. ``"function_call"``.
    :param data_json: The stored data, e.g. ``'{"call_id": "c1", "output": "ok"}'``.
    :returns: The API fields in serialization order, or ``None``.
    """
    to_fields = _STORED_API_FIELD_MAPPERS.get(item_type)
    if to_fields is None:
        return None
    raw = json.loads(data_json)
    return to_fields(raw) if type(raw) is dict else None


# ── Conversation items ─────────────────────────────────


class NewConversationItem(BaseModel):
    """
    An item that has not yet been persisted. No ID or timestamp.

    :param type: Item type, e.g. ``"message"``,
        ``"function_call"``.
    :param response_id: The task/response ID this item belongs to.
    :param data: The typed data payload (MessageData, etc.).
    :param created_by: Identity of the human actor who authored this
        item (e.g. ``"alice@example.com"``), or ``None`` for
        agent/tool/system-generated items and single-user mode.
        Mirrors the comment ``created_by`` contract.
    """

    type: str
    response_id: str
    data: ItemData
    created_by: str | None = None
    # Deterministic item id for idempotent appends. When set, the store uses
    # it as the item's id and treats an already-persisted item with this id
    # as the append's result instead of inserting a duplicate — the retry
    # contract for at-least-once producers (a transcript forwarder cannot
    # know whether a timed-out POST committed). Same 32-hex shape the store
    # mints itself; ``None`` keeps the store-assigned random id.
    stable_id: str | None = None
    status: Literal["completed", "in_progress", "incomplete", "failed"] = "completed"
    replaces_pending_id: str | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def check_type_matches_data(self) -> NewConversationItem:
        """
        Ensure ``type`` field is consistent with ``data`` model.

        :returns: The validated instance.
        :raises ValueError: If ``type`` does not match ``data``.
        """
        _validate_type_matches_data(self.type, self.data)
        if self.stable_id is not None and not re.fullmatch(r"[0-9a-f]{32}", self.stable_id):
            raise ValueError("stable_id must be a 32-char lowercase hex string")
        return self


class ConversationItem(BaseModel):
    """
    A persisted item with a store-assigned ID.

    :param id: Store-assigned item ID, e.g. ``"msg_abc123"``.
    :param type: Item type, e.g. ``"message"``,
        ``"function_call"``.
    :param status: Item status, e.g. ``"completed"``.
    :param response_id: The task/response ID this item belongs to.
    :param created_at: Unix epoch timestamp of creation.
    :param data: The typed data payload (MessageData, etc.).
    :param created_by: Identity of the human actor who authored this
        item, or ``None`` for agent/tool/system items and single-user
        mode. Lets owner and collaborator messages be distinguished.
    """

    id: str
    type: str
    status: str
    response_id: str
    created_at: int
    data: ItemData
    created_by: str | None = None
    # In-process signal only (excluded from every dump / API shape): ``True``
    # when an idempotent append found this item already persisted under its
    # ``stable_id``, so the caller can skip a duplicate's side effects.
    deduplicated: bool = Field(default=False, exclude=True)

    @model_validator(mode="after")
    def check_type_matches_data(self) -> ConversationItem:
        """
        Ensure ``type`` field is consistent with ``data`` model.

        :returns: The validated instance.
        :raises ValueError: If ``type`` does not match ``data``.
        """
        _validate_type_matches_data(self.type, self.data)
        return self

    def to_api_dict(self) -> dict[str, Any]:
        """
        Render the item as the flat, JSON-safe shape defined by API.md.

        Common fields (``id``, ``response_id``, ``type``, ``status``)
        come from the item; type-specific fields (``role``,
        ``content``, ``model``, ``name``, ``arguments``, …) come
        from ``self.data`` and are spread onto the top level.
        ``exclude_none=True`` drops absent optional fields (e.g.
        ``model`` on user messages) so they don't show up in the
        output. The return value contains only JSON-serializable
        primitives, so callers can pass it straight to
        :func:`json.dumps` without a custom encoder.

        Single source of truth for the flatten-for-API shape: both
        the ``/v1/sessions`` and ``/v1/conversations`` routes (via
        :func:`_to_api_item`) and the ``check_task`` tool
        (via :func:`_get_recent_activity_for_task`) consume it.

        :returns: Flat dict, e.g. for an assistant message::

            {
                "id": "msg_abc",
                "response_id": "resp_xyz",
                "type": "message",
                "status": "completed",
                "created_at": 1753900000,
                "role": "assistant",
                "content": [{"type": "output_text", "text": "hi"}],
                "model": "databricks-gpt-5-4",
            }
        """
        return {
            "id": self.id,
            "response_id": self.response_id,
            "type": self.type,
            "status": self.status,
            "created_at": self.created_at,
            **self.data.model_dump(exclude_none=True, by_alias=True),
            # created_by is present only for human-authored items;
            # omitted (not null) for agent/tool/system messages so the
            # two stay distinguishable, matching exclude_none above.
            **({"created_by": self.created_by} if self.created_by is not None else {}),
        }
