"""ClaudeSDKExecutor: run agents using the Claude Agent SDK.

Uses the ``claude-agent-sdk`` Python package to run Claude Code as the
underlying agent harness.  Omnigent tools are bridged into the SDK session
as MCP tools so Claude can call them alongside its built-in capabilities.

The SDK manages its own internal agent loop (tool calls, retries, context).
This executor translates the SDK message stream into Omnigent ExecutorEvents
and builds up the session History from observed tool-use blocks.

Requirements:
    pip install claude-agent-sdk          # optional dependency

Environment (direct Anthropic):
    ANTHROPIC_API_KEY – API key for Claude

Environment (Databricks-hosted Claude via native Anthropic Messages API):
    DATABRICKS_CONFIG_PROFILE – optional Databricks profile selector
    ~/.databrickscfg          – host + token profile for workspace access
    (or ~/.databrickscfg with a profile containing host + token)

    The executor builds ANTHROPIC_BASE_URL plus an invocation-local
    apiKeyHelper setting from Databricks credentials so Claude Code can
    refresh auth through ``databricks auth token`` while routing through
    the Databricks gateway.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import ExitStack, aclosing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from types import ModuleType
from typing import Any, NamedTuple, Protocol, TypeAlias, cast
from urllib.parse import urlsplit

from omnigent._platform import IS_WINDOWS, resolve_cli_binary, stable_user_id
from omnigent.cli_invocation import cli_invocation
from omnigent.databricks_ai_gateway import (
    CLAUDE_CODE_AGENT,
    is_databricks_ai_gateway_url,
    is_ug_route,
    with_gateway_attribution_lines,
)
from omnigent.inner import _proc
from omnigent.inner.bundle_skills import (
    ensure_bundle_plugin_manifest,
    stage_contained_bundle_skills,
)
from omnigent.inner.hook_scripts import subagent_router
from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.llms.adapters._content import parse_data_uri as _parse_replay_data_uri
from omnigent.models import model_catalog
from omnigent.models.claude_model_vocabulary import (
    ALIAS_MODEL_ENV_VARS,
    served_alias_pins,
    served_canonical_overrides,
)
from omnigent.models.model_metadata import concrete_reported_model
from omnigent.models.model_override import is_databricks_model_id
from omnigent.native.permission_modes import CLAUDE_PREAPPROVED_MODES
from omnigent.runtime.mcp_tool_result import decode_mcp_image_result
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.spec.types import RetryPolicy
from omnigent.telemetry.surface import harness_client_surface
from omnigent.util.json_serialization import json_dumps_transport_safe
from omnigent.util.json_types import JsonObject as _JsonObject
from omnigent.util.reasoning_effort import CLAUDE_EFFORTS, validate_effort

from ._subprocess_lifecycle import await_cleanup_task, close_anyio_subprocess_transport
from .agent_env import clean_agent_env, declared_passthrough
from .async_utils import run_sync_on_thread
from .claude_compaction import ClaudeCompactionTranscript, compaction_transport
from .claude_gateway_shim import (
    DATABRICKS_CLAUDE_ADAPTIVE_THINKING_PREFIXES,
    ClaudeGatewayShim,
    gateway_body_transform,
)
from .claude_model_access import ClaudeModelAccess, resolve_claude_model_access
from .claude_sdk_key_file import PrivateStaticKeyFile
from .datamodel import OSEnvSandboxSpec, OSEnvSpec
from .egress.controller import EgressProxyHandle, apply_egress_env, start_egress_proxy
from .egress.proxy import RequestBodyTransform
from .executor import (
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ExecutorRuntimeConnection,
    ExecutorUsage,
    LiveMcpHarnessNotRunning,
    LiveMcpReconnectRefused,
    LiveMcpServerStatus,
    LiveMcpServerUnknown,
    Message,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnCancelled,
    TurnComplete,
    classify_tool_result,
    describe_exception,
    is_interruption_marker,
    recorded_call_id,
    unterminated_turn_usage_reporter,
    without_tool_history,
)
from .model_credential import static_printf_secret as _static_printf_secret
from .model_signing import SIGNING_REJECTED_ERROR_CODE
from .native_attachments import (
    FRAMEWORK_NOTICE_BLOCK_TYPE,
    TEXT_INLINE_BUDGET_BYTES,
    UPLOAD_REFERENCE_KEY,
    WORKSPACE_ATTACHMENT_DIR,
    framework_context_ids,
    framework_notices,
    materialize_workspace_attachment,
    unresolved_attachment_marker,
    uses_filesystem_delivery,
    workspace_attachment_reference_line,
)
from .sandbox import (
    HarnessSandboxValidationError,
    SandboxPolicy,
    cleanup_private_tmpdir,
    create_exec_launcher,
    create_private_tmpdir,
    get_backend,
    harness_sandbox_preparation,
    resolve_sandbox,
    sandbox_hides_workspace_entry,
    validate_harness_sandbox,
    with_additional_read_roots,
    with_additional_write_files,
    with_additional_write_roots,
    with_spawn_env_allowlist,
)

logger = logging.getLogger(__name__)

# Default auth-token refresh cadence (ms) for the vendor-neutral gateway
# transport when ``HARNESS_CLAUDE_SDK_GATEWAY_AUTH_REFRESH_INTERVAL_MS`` is
# unset. Not Databricks-specific: the same fallback applies to any gateway
# producer (Databricks Unity Gateway or a generic key/gateway provider).
_GATEWAY_AUTH_REFRESH_MS = 900_000
_CLAUDE_CODE_ENABLE_TOOL_SEARCH_ENV = "ENABLE_TOOL_SEARCH"
_CLAUDE_CODE_ENABLE_CLAUDEAI_MCP_ENV = "ENABLE_CLAUDEAI_MCP_SERVERS"
# Claude Code floors a thinking budget at this size and requires max_tokens above it.
_CLAUDE_CODE_MIN_THINKING_BUDGET_TOKENS = 1024

# A fresh client's replayed history may fill this share of the context window,
# leaving room for Claude Code's prompt, tools and reply before it can compact.
_REPLAYED_HISTORY_WINDOW_SHARE = 0.5
# Overcounts English and code tokens, and approximates one token per CJK character.
_REPLAYED_HISTORY_BYTES_PER_TOKEN = 3
# An image's token cost does not follow its encoded size; this also floors a PDF's estimate.
_REPLAYED_ATTACHMENT_TOKEN_ESTIMATE = 2_000
# Share of the replay budget kept for the summary of history that does not fit.
_REPLAY_SUMMARY_BUDGET_SHARE = 0.2
# A summary longer than this is not worth the output tokens, whatever the window.
_REPLAY_SUMMARY_MAX_TOKENS = 16_000
# Summaries of summaries before an oversized restored history falls back to trimming.
_REPLAY_COMPACTION_MAX_ROUNDS = 3
# Bounds the wait before the first reply: summarizer calls per compaction and total time.
_REPLAY_SUMMARY_MAX_CALLS = 8
_REPLAY_COMPACTION_TIMEOUT_SECONDS = 900.0
# Suffix of the client key a summarizer CLI is registered under while it runs.
_REPLAY_SUMMARY_KEY_SUFFIX = "::replay-summary"
_REPLAY_SUMMARY_HEADING = (
    "[Summary of the earlier conversation, written when this session was restored:]"
)
# The CLI echoes each user message as one stdout line, so a replayed history with many
# images can exceed 10 MiB; this leaves headroom over the API's 32 MB request limit.
_CLI_STDOUT_LINE_LIMIT_BYTES = 64 * 1024 * 1024
# One text upload may fill at most this share of the context window before it
# is delivered to the workspace instead of the prompt.
_TEXT_UPLOAD_WINDOW_SHARE = 0.25
# The Omnigent file tools a workspace upload is read with.
_SYS_OS_READ_TOOL = "sys_os_read"
_SYS_OS_SHELL_TOOL = "sys_os_shell"

# Claude Code forwards the ANTHROPIC_CUSTOM_HEADERS value verbatim as
# request headers. The Databricks Unity Gateway only serves Claude requests
# in coding-agent mode when this header is present, so the Databricks
# gateway env (not the generic-provider gateway env) must carry it.
_ANTHROPIC_CUSTOM_HEADERS_ENV = "ANTHROPIC_CUSTOM_HEADERS"
_DATABRICKS_CODING_AGENT_HEADER = "x-databricks-use-coding-agent-mode: true"

CLAUDE_AUTH_FAILED_CODE = "claude_sdk_auth_failed"
CLAUDE_AUTH_FAILED_TITLE = "Claude Code could not authenticate"
CLAUDE_SAFETY_CHECK_UNAVAILABLE_CODE = "claude_sdk_safety_check_unavailable"
CLAUDE_SAFETY_CHECK_UNAVAILABLE_TITLE = "Claude Code's safety check is unavailable"
# PermissionDenied ``reason`` prefixes for auto mode's safety classifier failing to
# answer (rate limited, overloaded, network error) rather than judging the call.
_TRANSIENT_CLASSIFIER_DENIAL_REASONS = ("Classifier unavailable", "Stage 2 classifier error")
# Failed ResultMessages carry no structured auth signal (unlike api_retry's
# status), so Claude Code's (2.1.x) failure wording is the only input. A bare
# "Run /login" is insufficient: billing/device-enrollment errors suggest it too.
_CLAUDE_AUTH_FAILURE_MARKERS = (
    "failed to authenticate",
    "authentication failed",
    "authentication_error",
    "not authenticated",
    "not logged in",
    "not signed in",
    "login expired",
    "please login again",
    "run /login to sign in",
    "run /login to authenticate",
    "run /login and sign in",
    "oauth session expired",
    "oauth token revoked",
    "credential is expired or revoked",
    "invalid api key",
    "disabled api key authentication",
    # The refresh timed out on another process's refresh lock; signing in again clears it.
    "another claude code process is refreshing it",
)

# Claude Code ends its failure lines with "." or a " \u00b7 Run /login" clause.
_TRAILING_PUNCTUATION = ".!: \u00b7"


def is_claude_auth_failure_text(text: str) -> bool:
    """Whether *text* is Claude Code reporting that it could not authenticate."""
    normalized = " ".join(text.replace("`", "").lower().split())
    return any(marker in normalized for marker in _CLAUDE_AUTH_FAILURE_MARKERS)


def _claude_auth_remediation(*, databricks_profile: bool, gateway: bool) -> str:
    """The next step for a Claude Code authentication failure in this transport mode."""
    if databricks_profile:
        return "Check your selected ~/.databrickscfg profile."
    if gateway:
        return (
            "Check your provider's base URL and auth command (ANTHROPIC_BASE_URL / gateway auth)."
        )
    return (
        "Sign in to Claude Code on the host that runs this agent (`claude auth login`), "
        f"or run `{cli_invocation()} setup` there to give the agent a Claude API key or gateway."
    )


# ---------------------------------------------------------------------------
# TypeAliases for Omnigent JSON-shaped boundary values. The SDK exchanges
# heterogeneous dicts at the transport and tool boundaries — named aliases
# here keep the executor ``object``-free while isolating the justified
# ``explicit-any`` boundary to a single place, mirroring the peer
# ``openai_agents_sdk_executor`` / ``databricks_executor`` conventions.
# ---------------------------------------------------------------------------

# Parsed tool arguments / tool result dict — JSON-shaped bags exchanged
# with the Omnigent tool executor and the SDK's MCP bridge.
ToolArgs: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]
ToolResult: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# MCP response payload (``content`` + optional ``isError``) returned to the
# Claude SDK from each MCP tool handler.
McpResponse: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# Tool executor callable wired in by ``omnigent.Session``.
ToolExecutor: TypeAlias = Callable[[str, ToolArgs], Awaitable[ToolResult]]

# Elicitation handler wired in by :class:`ExecutorAdapter`. Kept SDK-agnostic
# so the adapter does not import ``claude_agent_sdk`` types.
ElicitationHandler: TypeAlias = Callable[
    [str, ToolArgs],
    Awaitable[bool],
]
FormElicitationHandler: TypeAlias = Callable[
    [str, ElicitationRequestParams], Awaitable[ElicitationResult]
]

# Adapter bridge: shows AskUserQuestion as a form; returns input+``answers`` or a deny reason.
AskQuestionHandler: TypeAlias = Callable[
    [ToolArgs],
    Awaitable[dict[str, Any] | str],
]

# Adapter bridge: reports a scheduled tool retry as
# ``(tool_name, attempt, max_attempts, delay_seconds, error_code, message)``.
ToolRetryNotifier: TypeAlias = Callable[[str, int, int, float, str, str], None]

# Opaque SDK artifacts whose concrete shape we don't touch directly:
# - ``SdkMcpTool``: returned by ``sdk.tool(...)`` decorator and passed back
#   to ``sdk.create_sdk_mcp_server(tools=...)`` without field access.
# - ``ClaudeAgentOptions``: the SDK's dataclass; fields set via attribute
#   assignment after construction rather than typed kwargs.
SdkMcpTool: TypeAlias = Any  # type: ignore[explicit-any]
SdkOptions: TypeAlias = Any  # type: ignore[explicit-any]


# ---------------------------------------------------------------------------
# SDK-private reach Protocols.
#
# Some SDK surfaces are dynamic and the lifecycle reaches below its public
# types. Protocols keep the handful of public and private attributes this
# executor touches explicit.
#
# The private reaches (``_query``, ``_transport``, ``_process``,
# ``_stderr_task`` / ``_stderr_task_group``, etc.) are necessary to tear
# down the CLI subprocess tree when the SDK's own ``disconnect()`` path is unsafe
# (different event loop / task) or hangs. The SDK does not expose a
# supported equivalent, so we treat the private attributes as part of
# our integration contract and document them here.
# ---------------------------------------------------------------------------


class _Process(Protocol):
    """Subset of ``anyio.abc.Process`` / ``asyncio.subprocess.Process``.

    These fields are standard on both process abstractions — the SDK's
    transport uses an anyio process but the shape matches the asyncio one
    for the attributes we touch.
    """

    pid: int | None
    returncode: int | None

    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    async def wait(self) -> int: ...


class _CancelScope(Protocol):
    def cancel(self) -> None: ...


class _TaskGroup(Protocol):
    cancel_scope: _CancelScope


class _TaskHandle(Protocol):
    """Private view of the SDK's detached stderr-reader task.

    Current ``claude-agent-sdk`` (>=0.2.x) runs the stderr reader as a
    single task exposed as ``_stderr_task`` with a ``cancel()`` method;
    older revs used an anyio task group (``_stderr_task_group``). The
    executor probes both shapes during force-close, so both are typed
    optional on ``_ClaudeTransport`` below.
    """

    def cancel(self) -> None: ...


class _ClaudeQuery(Protocol):
    """Private view of ``claude_agent_sdk._internal.query.Query``.

    ``_closed`` is the SDK's "stop accepting messages" flag. ``_tg`` was a
    per-query task group in older SDK revs — absent in current revs but
    still probed so this executor handles both shapes.
    """

    _closed: bool
    _tg: _TaskGroup | None


class _Stream(Protocol):
    """Structural view of an anyio text stream. Only ``aclose`` is actually
    available on the real ``TextReceiveStream`` / ``TextSendStream``; the
    ``close`` / ``transport`` attributes probed during teardown are
    historical belt-and-suspenders cleanup and no-op on the current SDK.
    """

    async def aclose(self) -> None: ...


class _ClaudeTransport(Protocol):
    """Private view of ``SubprocessCLITransport`` internals we tear down.

    Kept minimal — only the attributes ``_force_close_client`` touches.
    """

    _process: _Process | None
    _stdout_stream: _Stream | None
    _stdin_stream: _Stream | None
    _stderr_stream: _Stream | None
    _stderr_task: _TaskHandle | None
    _stderr_task_group: _TaskGroup | None
    _ready: bool


class _ClaudeClient(Protocol):
    """Structural view of ``claude_agent_sdk.ClaudeSDKClient``.

    Covers the public methods the executor calls plus the two private
    attributes it clears during a force-close. Test doubles (see
    ``tests/test_claude_sdk_executor.py``) satisfy this Protocol
    structurally via ``SimpleNamespace`` / custom classes.
    """

    _query: _ClaudeQuery | None
    _transport: _ClaudeTransport | None

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def query(
        self,
        prompt: str | AsyncIterator[_JsonObject],
        session_id: str = "",
    ) -> None: ...
    async def set_model(self, model: str | None) -> None: ...
    async def interrupt(self) -> None: ...
    async def get_mcp_status(self) -> Mapping[str, object]: ...
    async def reconnect_mcp_server(self, server_name: str) -> None: ...

    # receive_response yields heterogeneous SDK message objects — kept
    # as ``Any`` so the caller can ``isinstance``-narrow onto the SDK's
    # real types via ``_ClaudeSDK`` below without needing a union here.
    def receive_response(self) -> AsyncIterator[Any]: ...  # type: ignore[explicit-any]


class _StreamEventObj(Protocol):
    """Structural view of ``claude_agent_sdk.StreamEvent``."""

    event: dict[str, Any]  # type: ignore[explicit-any]  # SDK declares this as dict[str, Any]


class _AssistantMessageObj(Protocol):
    """Structural view of ``claude_agent_sdk.AssistantMessage``."""

    # Each content block is one of the SDK block classes; isinstance-narrowed
    # at the read sites below.
    content: list[Any]  # type: ignore[explicit-any]
    # The model the SDK actually used for this message, e.g.
    # ``"claude-opus-4-8"``. The only place the executor learns the concrete
    # model when the spec pins none and the gateway resolves it internally.
    model: str | None


class _UserMessageObj(Protocol):
    """Structural view of ``claude_agent_sdk.UserMessage``."""

    content: str | list[Any]  # type: ignore[explicit-any]


class _ResultMessageObj(Protocol):
    """Structural view of ``claude_agent_sdk.ResultMessage``."""

    result: str | None
    is_error: bool | None
    usage: dict[str, Any] | None  # type: ignore[explicit-any]


class _SystemMessageObj(Protocol):
    """Structural view of ``claude_agent_sdk.SystemMessage``."""

    subtype: str
    data: dict[str, Any]  # type: ignore[explicit-any]


class _TextBlockObj(Protocol):
    text: str


class _ThinkingBlockObj(Protocol):
    thinking: str


class _ToolUseBlockObj(Protocol):
    id: str
    name: str
    input: ToolArgs


class _ToolResultBlockObj(Protocol):
    tool_use_id: str
    content: str | list[dict[str, Any]] | None  # type: ignore[explicit-any]
    is_error: bool | None


class _ClaudeSDK(Protocol):
    """Structural view of the ``claude_agent_sdk`` module.

    Tests swap in a fake with matching attributes, so we mirror what the
    executor actually pulls off the module. The ``*Message`` / ``*Block``
    attributes are declared as ``type`` so they can be used both as
    ``isinstance`` second args and as Protocol-implementing factories.
    """

    # Factories / callables the executor invokes. ``Callable[..., X]``
    # expands to an implicit ``Any`` arg spec under
    # ``disallow_any_explicit`` — the SDK's construction kwargs are opaque
    # at our boundary so that's the right abstraction level here.
    ClaudeSDKClient: Callable[..., _ClaudeClient]  # type: ignore[explicit-any]
    ClaudeAgentOptions: Callable[..., Any]  # type: ignore[explicit-any]
    tool: Callable[..., Any]  # type: ignore[explicit-any]
    create_sdk_mcp_server: Callable[..., Any]  # type: ignore[explicit-any]

    # Classes used as isinstance second args. Declared as ``type`` so the
    # checker accepts them in isinstance() while the real attributes are
    # the SDK's concrete classes. Test doubles assign plain ``type``
    # objects which satisfy this shape.
    AssistantMessage: type
    UserMessage: type
    SystemMessage: type
    ResultMessage: type
    TextBlock: type
    ThinkingBlock: type
    ToolUseBlock: type
    ToolResultBlock: type


_CONNECT_TIMEOUT_SECONDS = 60.0
_QUERY_START_TIMEOUT_SECONDS = 30.0
_MCP_STATUS_TIMEOUT_SECONDS = 10.0
_MCP_RECONNECT_TIMEOUT_SECONDS = 30.0
# Leaves room under the harness adapter's 2s interrupt settle budget for the turn to end.
_INTERRUPT_TIMEOUT_SECONDS = 1.5
# When the response stream is quiet for this long we emit a warning,
# but keep waiting — a long-running native tool can legitimately block
# the stream far longer than any fixed deadline.
_STREAM_IDLE_WARN_SECONDS = 600.0

# ── Multimodal content block conversion ──────────────────────


def _get_inline_data_uri_info(value: Any) -> tuple[str, int] | None:  # type: ignore[explicit-any]
    """If ``value`` contains an inline ``data:*;base64,...`` URI, return its
    ``(media_type, base64_char_count)``; otherwise ``None``.

    A resolved attachment block looks like:

    .. code-block:: text

        {"type": "input_image",
         "filename": "screenshot.png",
         "image_url": "data:image/png;base64,iVBORw0KGgoAAAANS...=="}   # ~520k chars

    (non-image files carry the same payload under ``file_data`` instead of
    ``image_url``.) Returns e.g. ``("image/png", 519324)`` — the media type and
    payload size used to build the compact
    ``[image: screenshot.png, image/png, 519324 base64 chars]`` placeholder,
    so the raw base64 never lands in the ``Conversation so far:`` prompt text.
    """
    if isinstance(value, str):
        parsed = _parse_replay_data_uri(value)
        if parsed is not None:
            return parsed.media_type, len(parsed.data)
        return None
    if isinstance(value, list):
        for item in value:
            found = _get_inline_data_uri_info(item)
            if found is not None:
                return found
        return None
    if isinstance(value, dict):
        for item in value.values():
            found = _get_inline_data_uri_info(item)
            if found is not None:
                return found
    return None


def _redact_inline_base64(value: Any) -> Any:  # type: ignore[explicit-any]
    """Deep-replace inline base64 attachment payloads with a compact
    ``[attachment: …]`` marker, recursing through dict/list values. The fallback
    path for values that reach ``json.dumps`` (nested dicts, non-block content)
    so a resolver-produced base64 payload does not survive serialization.

    Two shapes are redacted: a whole-string ``data:*;base64,...`` URI (the
    resolver form under ``image_url`` / ``file_data``), and an Anthropic content
    block ``{"type": "image"|"document", "source": {"type": "base64", ...}}``
    (what the ``Read`` tool returns for an image file, carried in a
    ``function_call_output``). Neither is redacted when it appears as a dict
    key, tuple member, or substring embedded mid-text (the runner never emits
    those)."""
    if isinstance(value, str):
        parsed = _parse_replay_data_uri(value)
        if parsed is None:
            return value
        return f"[attachment: {parsed.media_type}, {len(parsed.data)} base64 chars]"
    if isinstance(value, list):
        return [_redact_inline_base64(item) for item in value]
    if isinstance(value, dict):
        source = value.get("source")
        if (
            value.get("type") in ("image", "document")
            and isinstance(source, dict)
            and source.get("type") == "base64"
        ):
            media_type = source.get("media_type") or "application/octet-stream"
            data = source.get("data")
            payload_chars = len(data) if isinstance(data, str) else 0
            kind = "image" if value.get("type") == "image" else "attachment"
            return {
                "type": "text",
                "text": f"[{kind}: {media_type}, {payload_chars} base64 chars]",
            }
        return {key: _redact_inline_base64(item) for key, item in value.items()}
    return value


def _text_block(text: str) -> _JsonObject:
    """Build an Anthropic text content block holding *text*."""
    return {"type": "text", "text": text}


def _coalesce_text_blocks(blocks: list[_JsonObject]) -> list[_JsonObject]:
    """
    Merge runs of adjacent text blocks into one newline-joined block.

    Keeps the replayed transcript readable as prose and makes the
    text-only history render byte-identical to a plain string prompt.

    :param blocks: Anthropic content blocks in transcript order.
    :returns: The same sequence with consecutive text blocks merged.
    """
    merged: list[_JsonObject] = []
    for block in blocks:
        if block.get("type") == "text" and merged and merged[-1].get("type") == "text":
            merged[-1] = _text_block(f"{merged[-1]['text']}\n{block['text']}")
        else:
            merged.append(block)
    return merged


def _structured_history_block(block: _JsonObject) -> _JsonObject | None:
    """
    Convert a resolved history attachment to a real Anthropic block.

    :param block: A prior-turn content block carrying an inline data URI.
    :returns: The ``image``/``document`` block, or ``None`` when the block
        is not a convertible attachment shape — the caller then falls back
        to the compact text marker rather than dropping the attachment.
    """
    if block.get("type") not in ("input_image", "input_file"):
        return None
    try:
        # Covers a malformed data URI and a bad base64 payload alike
        # (``binascii.Error`` subclasses ``ValueError``).
        converted = _to_anthropic_content_blocks([block])
    except ValueError:
        return None
    return converted[0] if converted else None


def _render_prior_content_blocks(content: object) -> list[_JsonObject]:
    """Render one prior message's content for the ``Conversation so far:``
    replay as Anthropic content blocks.

    Why this exists: ``_build_prompt`` only serializes prior history when
    ``resume_session=False`` — a *fresh* SDK client that must replay existing
    multimodal history (forked/shared sessions, sub-agents with
    ``pass_history=True``, or a client restarted mid-session). By that point a
    historical image/file block's ``file_id`` has already been resolved to a
    ``data:<media>;base64,...`` URI.

    Those resolved attachments are replayed as **structured** ``image`` /
    ``document`` blocks, interleaved in order with the surrounding text, so the
    cold-started client can actually inspect the image instead of reading a
    description of it. Structured blocks are also what keeps the prompt small:
    ``json.dumps()``-ing the block flattened the whole base64 payload into
    prompt TEXT, so the model tokenized the bytes as text rather than counting
    them as an image — seven ~390KB PNGs expand to ~2.5M tokens, and one real
    shared session hit a 3.5M-token prompt against a 1M limit.

    Anything that cannot become a structured block never leaks bytes into text.
    A resolver-produced inline attachment *value* — a whole-string
    ``data:*;base64,...`` under ``image_url`` / ``file_data``, including nested
    in dict/list values — is redacted, and an unconvertible attachment falls
    back to a compact ``[image/attachment: <id>, <media_type>, <N> base64
    chars]`` marker that preserves *that an attachment was present* without its
    bytes. An attachment the resolver never inlined renders as the visible
    "could not be loaded" marker. (This does not attempt to cover non-resolver
    shapes such as a data URI used as a dict key, a tuple member, or a substring
    embedded mid-text — the runner never emits those.)
    """
    if isinstance(content, str):
        sanitized = _redact_inline_base64(content)
        return [_text_block(str(sanitized))]
    if not isinstance(content, list):
        return [_text_block(json.dumps(_redact_inline_base64(content), ensure_ascii=True))]

    rendered: list[_JsonObject] = []
    for raw_block in content:
        block = cast(_JsonObject, raw_block) if isinstance(raw_block, dict) else None
        if block is not None:
            block_type = block.get("type")
            text = block.get("text")
            if block_type in ("input_text", "output_text", "text") and isinstance(text, str):
                rendered.append(_text_block(str(_redact_inline_base64(text))))
                continue

            inline_data = _get_inline_data_uri_info(block)
            if inline_data is not None:
                structured = _structured_history_block(block)
                if structured is not None:
                    rendered.append(structured)
                    continue
                media_type, payload_chars = inline_data
                kind = "image" if block_type == "input_image" else "attachment"
                identifier = block.get("filename") or block.get("file_id") or block_type
                rendered.append(
                    _text_block(
                        f"[{kind}: {identifier}, {media_type}, {payload_chars} base64 chars]"
                    )
                )
                continue

            if block.get("file_id"):
                # No inline bytes and no resolved payload: the resolver never
                # inlined this attachment. Serializing the raw block would read
                # as if the attachment were present; say it was lost instead.
                rendered.append(_text_block(unresolved_attachment_marker(block)))
                continue

        rendered.append(
            _text_block(json.dumps(_redact_inline_base64(raw_block), ensure_ascii=True))
        )
    return rendered


def _has_replayable_history(messages: list[Message]) -> bool:
    """Whether a fresh client must replay turns before the latest user message."""
    return sum(msg.get("role") == "user" for msg in messages) > 1


def _resolve_replay_context_window(
    declared_window: int | None, model: str | None, model_override: str | None
) -> int:
    """
    Resolve the context window a fresh client's history replay is sized for.

    :param declared_window: The spec's ``executor.context_window``, or ``None``.
    :param model: The spec model, e.g. ``"claude-sonnet-4-5"``, or ``None``.
    :param model_override: The session's model override, which takes
        precedence over the declared window.
    :returns: The window in tokens, or the shared fallback when unknown
        or not positive.
    """
    from omnigent.llms.context_window import (
        DEFAULT_CONTEXT_WINDOW,
        resolve_effective_context_window,
    )

    try:
        window = resolve_effective_context_window(
            declared_window, model, model_override=model_override
        )
    except ValueError:
        # A malformed AP_CONTEXT_WINDOW_OVERRIDE must not fail every restarted turn.
        logger.warning("ClaudeSDKExecutor: unreadable context window override", exc_info=True)
        return DEFAULT_CONTEXT_WINDOW
    return window if window and window > 0 else DEFAULT_CONTEXT_WINDOW


def _render_prior_message(message: Message) -> list[_JsonObject]:
    """
    Render one prior message as role-labelled blocks for the history replay.

    :param message: A prior inner :class:`Message`.
    :returns: Anthropic content blocks opening with the message's role.
    """
    role = str(message.get("role", "user")).replace("_", " ")
    raw_content = message.get("content")
    rendered = [] if raw_content is None else _render_prior_content_blocks(raw_content)
    if not rendered:
        rendered = [_text_block("")]
    # Label the message inline when it opens with text; an attachment
    # that leads the message gets the label on its own line instead.
    if rendered[0].get("type") == "text":
        rendered[0] = _text_block(f"{role}: {rendered[0]['text']}")
    else:
        rendered.insert(0, _text_block(f"{role}:"))
    return rendered


def _estimated_replay_tokens(blocks: list[_JsonObject]) -> int:
    """
    Estimate the prompt tokens one rendered prior message adds to a replay.

    :param blocks: The message's blocks from :func:`_render_prior_message`.
    :returns: A deliberately high estimate, so the replay stays under budget.
    """
    tokens = 0
    for block in blocks:
        source = block.get("source")
        if block.get("type") == "text":
            text = block.get("text")
        elif isinstance(source, dict) and source.get("type") == "text":
            text = source.get("data")
        elif block.get("type") == "document" and isinstance(source, dict):
            # A PDF is billed per page, so its encoded size stands in for its page count.
            payload_tokens = len(str(source.get("data", ""))) // _REPLAYED_HISTORY_BYTES_PER_TOKEN
            tokens += max(_REPLAYED_ATTACHMENT_TOKEN_ESTIMATE, payload_tokens)
            continue
        else:
            tokens += _REPLAYED_ATTACHMENT_TOKEN_ESTIMATE
            continue
        tokens += len(str(text).encode("utf-8")) // _REPLAYED_HISTORY_BYTES_PER_TOKEN
    return tokens


def _replay_omitted_count(prior: list[Message], budget: int | None) -> int:
    """
    Count the oldest prior messages a replay leaves out to fit *budget*.

    :param prior: Prior messages in transcript order.
    :param budget: Estimated replay tokens allowed, or ``None`` for no limit.
    :returns: How many messages from the start of *prior* do not fit.
    """
    if budget is None:
        return 0
    remaining_tokens = budget
    for kept, message in enumerate(reversed(prior)):
        remaining_tokens -= _estimated_replay_tokens(_render_prior_message(message))
        if remaining_tokens < 0:
            return _cut_past_omitted_tool_calls(prior, len(prior) - kept)
    return 0


def _cut_past_omitted_tool_calls(prior: list[Message], cut: int) -> int:
    """
    Move a replay cut past every tool result whose call it would omit.

    :param prior: Prior messages in transcript order.
    :param cut: How many of the oldest messages the budget omits.
    :returns: The cut, raised so no kept tool result lacks its call.
    """
    while True:
        omitted_calls = {
            recorded_call_id(message)
            for message in prior[:cut]
            if message.get("role") == "tool_call"
        }
        omitted_calls.discard(None)
        raised = cut
        for index in range(cut, len(prior)):
            if prior[index].get("role") != "tool_result":
                continue
            call_id = recorded_call_id(prior[index])
            # A result without an id belongs to the call before it.
            if call_id in omitted_calls or (call_id is None and index == raised):
                raised = index + 1
        if raised == cut:
            return cut
        cut = raised


def _split_replayed_history(
    messages: list[Message], budget: int | None
) -> tuple[list[Message], list[Message]]:
    """
    Split a fresh client's history into the messages a replay omits and the rest.

    :param messages: Conversation history ending at the turn's user message.
    :param budget: Estimated replay tokens allowed, or ``None`` for no limit.
    :returns: ``(omitted, retained)``, both in transcript order; *retained*
        keeps the latest user message.
    """
    if not _has_replayable_history(messages):
        return [], list(messages)
    latest_index = max(i for i, msg in enumerate(messages) if msg.get("role") == "user")
    prior_indices = [i for i in range(len(messages)) if i != latest_index]
    omitted_count = _replay_omitted_count([messages[i] for i in prior_indices], budget)
    omitted_indices = set(prior_indices[:omitted_count])
    return (
        [messages[i] for i in sorted(omitted_indices)],
        [msg for i, msg in enumerate(messages) if i not in omitted_indices],
    )


def _replay_summary_parts(message: Message) -> list[str | _JsonObject]:
    """
    Render one message for the replay summarizer.

    :param message: A prior inner :class:`Message`.
    :returns: Role-labelled text, including a text document's decoded contents,
        with each image or PDF as its own Anthropic block in order, e.g.
        ``["user: Here", {"type": "image", ...}]``.
    """
    parts: list[str | _JsonObject] = []
    lines: list[str] = []
    for block in _render_prior_message(message):
        source = block.get("source")
        if block.get("type") == "text":
            lines.append(str(block.get("text", "")))
        elif isinstance(source, dict) and source.get("type") == "text":
            lines.append(f"[document]\n{source.get('data', '')}")
        else:
            if lines:
                parts.append("\n".join(lines))
                lines = []
            parts.append(block)
    if lines:
        parts.append("\n".join(lines))
    return parts


def _split_utf8(text: str, max_bytes: int) -> list[str]:
    """
    Split *text* into pieces of at most *max_bytes* UTF-8 bytes, losing nothing.

    :param text: Text to split.
    :param max_bytes: Largest piece size in bytes, at least ``4``.
    :returns: The pieces in order.
    """
    # Lone surrogates from JSON input cannot be encoded; they are not readable text anyway.
    encoded = text.encode("utf-8", errors="replace")
    pieces: list[str] = []
    start = 0
    while start < len(encoded):
        end = min(start + max_bytes, len(encoded))
        # Back off to a character boundary: continuation bytes are 0b10xxxxxx.
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
            end -= 1
        pieces.append(encoded[start:end].decode("utf-8"))
        start = end
    return pieces


_REPLAY_SUMMARY_SEPARATOR = "\n\n"


def _replay_summary_chunks(messages: list[Message], chunk_tokens: int) -> list[list[_JsonObject]]:
    """
    Group messages into transcripts that each fit one summarizer call.

    :param messages: Messages to summarize, in transcript order.
    :param chunk_tokens: Estimated tokens one transcript may use, e.g. ``40000``.
    :returns: Transcripts in order, each as Anthropic blocks: text pieces joined
        by blank lines, with images and PDFs between them. Text larger than one
        transcript is split across consecutive ones.
    :raises RuntimeError: If one image or PDF alone exceeds a transcript.
    """
    max_bytes = max(chunk_tokens * _REPLAYED_HISTORY_BYTES_PER_TOKEN, 4)
    chunks: list[list[str | _JsonObject]] = []
    current: list[str | _JsonObject] = []
    current_bytes = 0
    separator = _REPLAY_SUMMARY_SEPARATOR
    for message in messages:
        for part in _replay_summary_parts(message):
            pieces: list[str | _JsonObject] = (
                list(_split_utf8(part, max_bytes)) if isinstance(part, str) else [part]
            )
            for piece in pieces:
                if isinstance(piece, str):
                    size = len(piece.encode("utf-8"))
                else:
                    size = _estimated_replay_tokens([piece]) * _REPLAYED_HISTORY_BYTES_PER_TOKEN
                    if size > max_bytes:
                        raise RuntimeError("an attachment is too large to summarize")
                # Joining adds a separator before every piece but the first.
                if current and current_bytes + len(separator) + size > max_bytes:
                    chunks.append(current)
                    current, current_bytes = [], 0
                current_bytes += size + (len(separator) if current else 0)
                current.append(piece)
    if current:
        chunks.append(current)
    return [_joined_summary_blocks(chunk) for chunk in chunks]


def _joined_summary_blocks(parts: Sequence[str | _JsonObject]) -> list[_JsonObject]:
    """
    Join summarizer parts into Anthropic blocks, merging adjacent text.

    :param parts: Text pieces and attachment blocks, in order.
    :returns: Blocks whose consecutive text pieces are joined by blank lines.
    """
    blocks: list[_JsonObject] = []
    texts: list[str] = []
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
            continue
        if texts:
            blocks.append(_text_block(_REPLAY_SUMMARY_SEPARATOR.join(texts)))
            texts = []
        blocks.append(part)
    if texts:
        blocks.append(_text_block(_REPLAY_SUMMARY_SEPARATOR.join(texts)))
    return blocks


def _replay_summary_request(
    transcript: list[_JsonObject], previous_summary: str, summary_tokens: int
) -> str | list[_JsonObject]:
    """
    Build one summarizer prompt for a slice of the omitted history.

    :param transcript: The slice, from :func:`_replay_summary_chunks`.
    :param previous_summary: Summary of the history before the slice, or ``""``.
    :param summary_tokens: Token budget for the summary, e.g. ``8000``.
    :returns: The prompt text, or Anthropic blocks when the slice holds an
        image or PDF.
    """
    # Ask for half the allowance: the replay estimate counts words generously.
    words = max(summary_tokens // 2, 50)
    opening = ""
    if previous_summary:
        opening = f"Summary of the conversation before this part:\n{previous_summary}\n\n"
    parts: list[str | _JsonObject] = [f"{opening}Conversation:"]
    for block in transcript:
        text = block.get("text")
        parts.append(text if block.get("type") == "text" and isinstance(text, str) else block)
    parts.append(
        "Summarize the conversation above, including the earlier summary if there is "
        f"one, in at most {words} words. Reply with the summary only."
    )
    blocks = _joined_summary_blocks(parts)
    if all(block.get("type") == "text" for block in blocks):
        return "\n\n".join(str(block["text"]) for block in blocks)
    return blocks


def _input_item_id(message: Message) -> str | None:
    """The stored item id of a turn's initiating message, when it has one."""
    item_id = message.get("input_item_id")
    return item_id if isinstance(item_id, str) and item_id else None


def _checkpoint_item(message: Message) -> _JsonObject:
    """
    Convert an inner message to the session item a compaction checkpoint stores.

    Tool history becomes assistant text, as the replay renders it, because a
    checkpoint holds only conversation messages.

    :param message: An inner :class:`Message`.
    :returns: A ``message`` item, e.g.
        ``{"type": "message", "role": "user", "content": "hi"}``.
    """
    role = str(message.get("role", "user"))
    content = message.get("content")
    if role in ("user", "assistant", "system") and isinstance(content, (str, list)):
        if isinstance(content, list):
            content = _checkpoint_content(content)
        return {"type": "message", "role": role, "content": content}
    text = "\n".join(
        str(block.get("text", "")) for block in _render_prior_message(message) if "text" in block
    )
    # Tool output is the assistant's own work, never the user's words.
    return {"type": "message", "role": "assistant", "content": text}


def _checkpoint_content(content: list[object]) -> list[object]:
    """
    Store each resolved upload as its reference, which a reload resolves again.

    The resize notice after a swapped upload is dropped too; resolving restores it.

    :param content: A message's content blocks, attachments inlined.
    :returns: The blocks with each referenced upload's bytes replaced by its
        ``file_id``, e.g. ``{"type": "input_image", "file_id": "file_1"}``.
    """
    stored: list[object] = []
    swapped = False
    for block in content:
        if isinstance(block, dict):
            if swapped and block.get("type") == FRAMEWORK_NOTICE_BLOCK_TYPE:
                swapped = False
                continue
            reference = block.get(UPLOAD_REFERENCE_KEY)
            if isinstance(reference, str) and reference and _get_inline_data_uri_info(block):
                drop = ("image_url", "file_data", UPLOAD_REFERENCE_KEY)
                stored.append(
                    {**{k: v for k, v in block.items() if k not in drop}, "file_id": reference}
                )
                swapped = True
                continue
        swapped = False
        stored.append(block)
    return stored


# Checkpoint blocks whose content is text rather than an attachment.
_CHECKPOINT_TEXT_BLOCK_TYPES = frozenset({"text", "input_text", "output_text"})


def _checkpoint_survives_storage(messages: list[Message]) -> bool:
    """
    Whether storing a checkpoint of *messages* keeps every attachment in it.

    Storage strips inline payloads, and a resolved attachment no longer carries
    the upload reference a reload would fetch it back through. Text is not
    checked: a data URI quoted in text is shortened the same way in any history.

    :param messages: Inner messages the checkpoint would replay.
    :returns: ``False`` when storage would drop an attachment or reject the checkpoint.
    """
    from omnigent.entities.conversation import CompactionData

    items = [_checkpoint_item(message) for message in messages]
    try:
        stored = CompactionData(
            summary="", last_item_id="", token_count=0, compacted_messages=items
        ).compacted_messages
    except ValueError:
        return False
    return _checkpoint_attachments(stored or []) == _checkpoint_attachments(items)


def _checkpoint_attachments(items: list[_JsonObject]) -> list[object]:
    """The non-text content blocks of checkpoint items, in order."""
    return [
        block
        for item in items
        if isinstance(item.get("content"), list)
        for block in item["content"]
        if not (isinstance(block, dict) and block.get("type") in _CHECKPOINT_TEXT_BLOCK_TYPES)
    ]


@dataclass
class _ReplayCompaction:
    """A restored history compacted to fit a fresh client's replay budget.

    :param summary: Summary of the messages the replay would have omitted.
    :param messages: Summary message followed by the retained history.
    """

    summary: str
    messages: list[Message]


# Billing buckets a summarizer call adds to its turn; window fill is measured separately.
_SUMMARY_BILLING_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


@dataclass
class _SummaryBilling:
    """Usage of the restored-history summarizer calls one turn made.

    :param usage: Summed billing buckets, e.g. ``{"input_tokens": 900}``.
    :param model: Model the summarizer ran on, for pricing.
    """

    usage: dict[str, int] = field(default_factory=dict)
    model: str | None = None

    def add(self, usage: object, model: str | None) -> None:
        """
        Add one summarizer call's ``ResultMessage.usage``.

        :param usage: The call's usage dict as the SDK reported it.
        :param model: The model the call ran on.
        """
        if not isinstance(usage, dict):
            return
        for key in _SUMMARY_BILLING_KEYS:
            value = usage.get(key)
            if isinstance(value, int):
                self.usage[key] = self.usage.get(key, 0) + value
        self.model = self.model or model

    def merged_into(
        self,
        turn_usage: dict[str, Any] | None,  # type: ignore[explicit-any]
    ) -> dict[str, Any] | None:  # type: ignore[explicit-any]
        """
        Add the summarizer's billing to a terminal event's usage.

        :param turn_usage: The turn's own usage, or ``None``.
        :returns: Usage whose billing buckets and ``total_tokens`` include the
            summarizer's calls; ``context_tokens`` is left as the turn measured it.
        """
        if not self.usage:
            return turn_usage
        merged = dict(turn_usage or {})
        for key, value in self.usage.items():
            merged[key] = (merged.get(key) or 0) + value
        merged["total_tokens"] = (merged.get("input_tokens") or 0) + (
            merged.get("output_tokens") or 0
        )
        merged["model"] = merged.get("model") or self.model
        return merged


def _llm_request_policy_data(
    *,
    model: str | None,
    prompt: str | list[_JsonObject],
    tools_count: int,
    system_prompt: str | None,
) -> _JsonObject:
    """
    Build the ``PHASE_LLM_REQUEST`` payload for one model round trip.

    :param model: The request's model, e.g. ``"claude-sonnet-4-5"``.
    :param prompt: The prompt sent, as text or Anthropic content blocks.
    :param tools_count: How many tools the request advertises.
    :param system_prompt: The request's system prompt, if any.
    :returns: The payload the policy evaluator receives.
    """
    last_user_message = ""
    if isinstance(prompt, str):
        last_user_message = prompt[:500]
    else:
        parts: list[str] = []
        for block in prompt:
            text = block.get("text")
            if block.get("type") in ("text", "input_text") and isinstance(text, str):
                parts.append(text)
        last_user_message = " ".join(parts)[:500]
    return {
        "model": model,
        "messages_count": len(prompt) if isinstance(prompt, list) else 1,
        "tools_count": tools_count,
        "system_prompt_preview": (system_prompt[:200] if system_prompt else ""),
        "last_user_message": last_user_message,
    }


def _replay_summary_message(summary: str) -> Message:
    """
    Wrap a restored history's summary as the message that replaces it.

    :param summary: Summary text from the summarizer.
    :returns: A user message, the shape Claude Code gives its own summaries.
    """
    return {"role": "user", "content": f"{_REPLAY_SUMMARY_HEADING}\n\n{summary}"}


def _replay_summary_system_prompt() -> str:
    """The shared summarization instructions, as the summarizer CLI's system prompt."""
    from omnigent.llms.summarize import build_summarization_prompt

    return build_summarization_prompt([])


def _replay_summary_options(
    sdk: _ClaudeSDK, options: SdkOptions, *, strict_mcp_config: bool
) -> SdkOptions:
    """
    Derive launch options for a CLI that only summarizes and can run no tool.

    The copy keeps the turn's model, credentials, gateway and sandbox settings.

    :param sdk: The SDK module, for its hook matcher.
    :param options: The turn's launch options; left unchanged.
    :param strict_mcp_config: Whether to skip the user's MCP servers; off where
        a managed MCP config makes Claude Code refuse the flag.
    :returns: Options without tools, MCP servers, skills, plugins or hooks,
        reading the same settings files as the turn; every MCP tool is denied
        by rule, and any other tool call that remains reachable is denied.
    :raises ValueError: If the turn's settings are not a JSON object.
    """
    settings = json.loads(getattr(options, "settings", None) or "{}")
    if not isinstance(settings, dict):
        raise ValueError("Claude CLI settings must be a JSON object")
    # Settings hooks would run for each summary; managed-policy hooks still do.
    settings["disableAllHooks"] = True
    summary_options = copy.copy(options)
    summary_options.settings = json.dumps(settings, separators=(",", ":"))
    # Deny rules outrank any allow rule in settings, and hold without hooks.
    summary_options.disallowed_tools = [
        *(getattr(options, "disallowed_tools", None) or []),
        "mcp__*",
        *([] if strict_mcp_config else _managed_mcp_server_deny_rules()),
    ]
    summary_options.env = dict(getattr(options, "env", None) or {})
    summary_options.system_prompt = _replay_summary_system_prompt()
    summary_options.tools = []
    summary_options.allowed_tools = []
    summary_options.mcp_servers = {}
    summary_options.strict_mcp_config = strict_mcp_config
    # Managed MCP servers still load; a pre-tool hook denies them in every mode.
    summary_options.permission_mode = "default"
    summary_options.can_use_tool = _deny_replay_summary_tool
    hook_matcher = getattr(sdk, "HookMatcher", None)
    summary_options.hooks = (
        {"PreToolUse": [hook_matcher(matcher=None, hooks=[_deny_replay_summary_hook])]}
        if hook_matcher is not None
        else None
    )
    summary_options.agents = None
    summary_options.plugins = []
    # Without skills the SDK stops defaulting the setting sources; keep the turn's.
    setting_sources = getattr(options, "setting_sources", None)
    if setting_sources is None and getattr(options, "skills", None) is not None:
        setting_sources = ["user", "project"]
    summary_options.setting_sources = setting_sources
    summary_options.skills = None
    summary_options.max_turns = 1
    summary_options.include_partial_messages = False
    summary_options.stderr = _log_replay_summary_stderr
    return summary_options


def _managed_mcp_server_deny_rules() -> list[str]:
    """
    Deny rules naming each server in Claude Code's enterprise MCP config.

    :returns: Rules such as ``["mcp__corp_search"]``, for CLIs that predate ``mcp__*``.
    """
    from omnigent.host.mcp_inventory import managed_claude_mcp_config

    _present, servers = managed_claude_mcp_config()
    return [f"mcp__{re.sub(r'[^a-zA-Z0-9_-]', '_', str(name))}" for name in servers]


async def _deny_replay_summary_hook(
    _payload: Any,  # type: ignore[explicit-any]  # HookInput TypedDict
    _tool_use_id: str | None,
    _context: Any,  # type: ignore[explicit-any]  # HookContext
) -> dict[str, Any]:  # type: ignore[explicit-any]  # HookJSONOutput
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Summarizing history uses no tools.",
        }
    }


async def _deny_replay_summary_tool(
    _tool_name: str,
    _tool_input: dict[str, Any],  # type: ignore[explicit-any]  # SDK tool input
    _context: Any,  # type: ignore[explicit-any]  # ToolPermissionContext
) -> Any:  # type: ignore[explicit-any]  # PermissionResult
    from claude_agent_sdk import PermissionResultDeny

    return PermissionResultDeny(message="Summarizing history uses no tools.")


def _log_replay_summary_stderr(line: str) -> None:
    logger.debug("Claude CLI stderr (replay summary): %s", line)


def _parse_data_uri(uri: str) -> tuple[str, str]:
    """
    Parse a ``data:`` URI into ``(media_type, base64_data)``.

    :param uri: A data URI, e.g.
        ``"data:image/png;base64,iVBOR..."``.
    :returns: Tuple of ``(media_type, base64_payload)``.
    :raises ValueError: If the URI is not a valid ``data:`` URI.
    """
    if not uri.startswith("data:"):
        raise ValueError(f"Not a data URI: {uri[:40]!r}")
    header, _, payload = uri[5:].partition(",")
    media_type = header.replace(";base64", "")
    return media_type, payload


def _to_anthropic_content_blocks(
    blocks: Sequence[object],
) -> list[_JsonObject]:
    """
    Convert Responses API content blocks to Anthropic Messages
    API content block format.

    Mapping:

    - ``input_text`` / ``output_text`` → ``{"type": "text", ...}``
    - ``input_image`` (with ``image_url`` data URI) →
      ``{"type": "image", "source": {"type": "base64", ...}}``
    - ``input_file`` (with ``file_data`` data URI) →
      ``{"type": "document", "source": {"type": "base64", ...}}``

    :param blocks: Responses API content block dicts.
    :returns: Anthropic API content block dicts.
    """
    result: list[_JsonObject] = []
    for raw_block in blocks:
        if not isinstance(raw_block, dict):
            raise ValueError("Anthropic content blocks must be objects")
        block = cast(_JsonObject, raw_block)
        block_type = block.get("type")
        if block_type in ("input_text", "output_text", "text"):
            result.append({"type": "text", "text": block["text"]})
        elif block_type == "input_image":
            image_url = block.get("image_url")
            if not isinstance(image_url, str) or not image_url:
                raise ValueError(
                    "input_image block is missing the 'image_url' field. "
                    "Upload the image via the session files API and reference "
                    "it by file_id so the content resolver can inline it."
                )
            if not image_url.startswith("data:"):
                raise ValueError(
                    "input_image block has a URL instead of a data URI. "
                    "Upload the image via the session files API and reference "
                    "it by file_id instead."
                )
            media_type, data = _parse_data_uri(image_url)
            result.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": data,
                    },
                }
            )
        elif block_type == "input_file":
            file_data = block.get("file_data")
            if not isinstance(file_data, str) or not file_data:
                raise ValueError(
                    "input_file block is missing the 'file_data' field. "
                    "Upload the file via the session files API and reference "
                    "it by file_id so the content resolver can inline it."
                )
            if not file_data.startswith("data:"):
                raise ValueError(
                    "input_file block has a URL instead of a data URI. "
                    "Upload the file via the session files API and reference "
                    "it by file_id instead."
                )
            media_type, data = _parse_data_uri(file_data)
            if media_type == "application/pdf":
                # Anthropic's base64 document source only accepts PDF.
                result.append(
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": data,
                        },
                    }
                )
            else:
                # All other text files (markdown, plain text, code, etc.)
                # must use Anthropic's "text" source type with decoded content.
                text_content = base64.b64decode(data).decode("utf-8", errors="replace")
                result.append(
                    {
                        "type": "document",
                        "source": {
                            "type": "text",
                            "media_type": "text/plain",
                            "data": text_content,
                        },
                    }
                )
    return result


def _is_text_upload(block: object) -> bool:
    """
    Whether *block* is an upload :func:`_to_anthropic_content_blocks` inlines as text.

    Checks the prefix only, so scanning a long history copies no payloads.
    Files the upload route delivers through the filesystem are excluded:
    their bytes are not text even when they reach this harness.

    :param block: A message content block.
    :returns: True for an ``input_file`` data URI of any type but PDF.
    """
    if not isinstance(block, dict) or block.get("type") != "input_file":
        return False
    media_type = _upload_media_type(block.get("file_data"))
    if media_type is None or media_type == "application/pdf":
        return False
    filename = block.get("filename")
    return not uses_filesystem_delivery(filename if isinstance(filename, str) else None, block)


def _upload_media_type(file_data: object) -> str | None:
    """
    Read a data URI's media type as :func:`_parse_data_uri` does, without copying the payload.

    :param file_data: An ``input_file`` block's ``file_data``, e.g. ``"data:text/csv;base64,..."``.
    :returns: The media type, e.g. ``"text/csv"``, or ``None`` when it is not a data URI.
    """
    if not isinstance(file_data, str) or not file_data.startswith("data:"):
        return None
    header_end = file_data.find(",", 0, 512)
    if header_end < 0:
        return None
    return file_data[5:header_end].replace(";base64", "")


def _base64_decoded_size(payload: str) -> int:
    """Return the byte length *payload* decodes to, e.g. ``3`` for ``"YWJj"``."""
    return len(payload) * 3 // 4 - payload[-2:].count("=")


def _text_upload_budget_bytes(context_window: int) -> int:
    """
    Raw size of the text uploads one message may inline.

    :param context_window: The turn model's context window in tokens, e.g. ``200000``.
    :returns: The smaller of :data:`TEXT_INLINE_BUDGET_BYTES` and the bytes
        filling :data:`_TEXT_UPLOAD_WINDOW_SHARE` of the window.
    """
    window_share = int(
        context_window * _TEXT_UPLOAD_WINDOW_SHARE * _REPLAYED_HISTORY_BYTES_PER_TOKEN
    )
    return min(TEXT_INLINE_BUDGET_BYTES, window_share)


@dataclass(frozen=True)
class _UploadReaders:
    """
    The agent's file tools a workspace upload is read with.

    :param workspace: Absolute session working directory the ``sys_os_*``
        tools are rooted at.
    :param has_shell: Whether ``sys_os_shell`` can read byte ranges of a
        file whose lines are too long to page with ``sys_os_read``.
    """

    workspace: pathlib.Path
    has_shell: bool


def _deliver_text_upload(
    block: _JsonObject, payload: str, budget_bytes: int, readers: _UploadReaders
) -> object:
    """
    Swap a text upload for a reference to a copy in the workspace.

    :param block: The upload's content block.
    :param payload: Its base64 payload.
    :param budget_bytes: Largest size one line may have without ``sys_os_shell``,
        since ``sys_os_read`` returns whole lines.
    :param readers: Where the agent reads the copy, and with which tools.
    :returns: An ``input_text`` block holding the reference line, or *block*
        unchanged when the copy could not be written or read.
    """
    try:
        raw = base64.b64decode(payload)
    except ValueError:
        return block
    # Write what the model would have read inline, so the text reader opens it.
    text = raw.decode("utf-8", errors="replace")
    if "\x00" in text:
        # The file reader treats NUL bytes as binary and would show no text.
        return block
    lines = text.splitlines(keepends=True)
    long_lines = any(len(line.encode("utf-8")) > budget_bytes for line in lines)
    if long_lines and not readers.has_shell:
        return block
    contents = text.encode("utf-8")
    filename = block.get("filename")
    path = materialize_workspace_attachment(
        filename if isinstance(filename, str) else None, contents, readers.workspace
    )
    if path is None:
        logger.warning("ClaudeSDKExecutor: keeping a large text upload inline")
        return block
    media_type = (_upload_media_type(block.get("file_data")) or "").partition(";")[0]
    reference = workspace_attachment_reference_line(
        path,
        filename=filename if isinstance(filename, str) and filename else path.name,
        media_type=media_type or "text/plain",
        size_bytes=len(contents),
        line_count=len(lines),
        long_lines=long_lines,
    )
    return {"type": "input_text", "text": reference}


def _deliver_message_text_uploads(
    content: list[object], budget_bytes: int, readers: _UploadReaders
) -> list[object]:
    """
    Keep one message's text uploads within *budget_bytes*, delivering the rest.

    Uploads are kept inline in order while their total fits, so a replay
    makes the same choice as the first turn.

    :param content: The message's content blocks.
    :param budget_bytes: Total raw size of the uploads the message may inline.
    :param readers: Where the agent reads delivered uploads.
    :returns: The content with delivered uploads replaced by reference lines.
    """
    delivered: list[object] = []
    inlined_bytes = 0
    for block in content:
        if not _is_text_upload(block):
            delivered.append(block)
            continue
        upload = cast(_JsonObject, block)
        payload = str(upload["file_data"]).partition(",")[2]
        size = _base64_decoded_size(payload)
        if inlined_bytes + size <= budget_bytes:
            inlined_bytes += size
            delivered.append(upload)
            continue
        replacement = _deliver_text_upload(upload, payload, budget_bytes, readers)
        if replacement is upload:
            inlined_bytes += size
        delivered.append(replacement)
    return delivered


def _deliver_text_uploads(
    messages: list[Message], budget_bytes: int, readers: _UploadReaders
) -> list[Message]:
    """
    Deliver user messages' text uploads over *budget_bytes* to the workspace.

    Applies to the latest message and to replayed history alike, so a reload
    sends the same reference line as the first turn instead of the bytes.

    :param messages: Conversation history as inner :class:`Message` dicts.
    :param budget_bytes: Total raw size of the uploads one message may inline.
    :param readers: Where the agent reads delivered uploads.
    :returns: The messages, with changed ones copied.
    """
    delivered: list[Message] = []
    for message in messages:
        content = message.get("content")
        if (
            message.get("role") != "user"
            or not isinstance(content, list)
            or not any(map(_is_text_upload, content))
        ):
            delivered.append(message)
            continue
        swapped = _deliver_message_text_uploads(content, budget_bytes, readers)
        delivered.append({**message, "content": swapped})
    return delivered


async def _multimodal_message_iter(
    content_blocks: list[_JsonObject],
    *,
    session_id: str,
) -> AsyncIterator[_JsonObject]:
    """
    Yield a single structured user message dict for the Claude
    SDK's ``AsyncIterable[dict]`` query path.

    The SDK transport writes each yielded dict as a JSONL line to
    the CLI's stdin. The CLI forwards the content blocks to the
    Anthropic Messages API, which supports multimodal input.

    :param content_blocks: Anthropic API content block dicts
        (output of :func:`_to_anthropic_content_blocks`).
    :param session_id: The SDK session identifier.
    :yields: A single message dict.
    """
    yield {
        "type": "user",
        "message": {"role": "user", "content": content_blocks},
        "parent_tool_use_id": None,
        "session_id": session_id,
    }


# Diagnostic knob: when set (any truthy value), skip wrapping the CLI
# via ``create_exec_launcher``. Used to isolate whether the silent
# connect hang is sandbox-related vs. inside the binary itself.
_NO_SANDBOX_ENV = "OMNIGENT_CLAUDE_SDK_NO_SANDBOX"

# Env override for an explicit claude binary, mirroring codex's
# OMNIGENT_CODEX_PATH. Set this when claude lives on a PATH the host
# daemon doesn't inherit (e.g. an nvm-managed global bin dir).
_CLAUDE_PATH_ENV = "OMNIGENT_CLAUDE_PATH"


def _call_context_tokens(call_usage: dict[str, Any]) -> int:  # type: ignore[explicit-any]
    """Window fill after one model call: its prompt plus its reply.

    :param call_usage: One API call's ``usage`` dict, e.g.
        ``{"input_tokens": 500, "cache_read_input_tokens": 10300, "output_tokens": 40}``.
    :returns: ``input + cache_creation + cache_read + output`` for that call.
    """
    return sum(
        call_usage.get(key) or 0
        for key in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
    )


def _main_session_call_usage(
    usage: object,
    parent_tool_use_id: object,
) -> dict[str, Any] | None:  # type: ignore[explicit-any]
    """Return one main-session model call's usage, or ``None`` to ignore it.

    Subagent (Task tool) traffic carries a ``parent_tool_use_id`` and never
    measures the parent's window; an empty or all-zero usage (a synthetic
    message) measures nothing.

    :param usage: The call's ``usage`` payload as the SDK delivered it.
    :param parent_tool_use_id: The message's ``parent_tool_use_id``; ``None``
        for the main session.
    :returns: A copy of ``usage``, or ``None``.
    """
    if parent_tool_use_id is not None or not isinstance(usage, dict):
        return None
    if not _call_context_tokens(usage):
        return None
    return dict(usage)


def _usage_from_observed_call(
    last_call_usage: dict[str, Any] | None,  # type: ignore[explicit-any]
    model: str | None,
) -> dict[str, Any] | None:  # type: ignore[explicit-any]
    """Synthesize turn usage from the last observed main-session call.

    Used when a turn ends without ``ResultMessage`` usage (early stream
    close, terminal error, executor exception): the most recent call's
    usage is the best available window fill, so the context-occupancy
    meter can still advance.

    :param last_call_usage: The last main-session call's usage dict, or
        ``None`` when no API call started.
    :param model: Harness-reported model for cost pricing, e.g.
        ``"claude-sonnet-4-20250514"``.
    :returns: A usage dict shaped like ``TurnComplete.usage``
        (``output_tokens`` reports 0 — unknown on an incomplete turn),
        or ``None`` when nothing was observed.
    """
    if last_call_usage is None:
        return None
    ctx_in = last_call_usage.get("input_tokens") or 0
    # ``total_tokens`` is billing-shaped (non-cache input only, no output on
    # an incomplete turn); ``context_tokens`` is window fill, so it includes
    # the cache buckets. The two intentionally differ.
    return {
        "input_tokens": ctx_in,
        "output_tokens": 0,
        "total_tokens": ctx_in,
        "context_tokens": _call_context_tokens(last_call_usage),
        "model": model,
    }


def _sandbox_disabled_by_env() -> bool:
    """``True`` when the diagnostic bypass env var is set to a truthy
    value. Emits a WARNING on activation so CI output unambiguously
    confirms the bypass was in effect for a given run.
    """
    if os.environ.get(_NO_SANDBOX_ENV):
        logger.warning(
            "Sandbox diagnostic bypass requested (%s is set).",
            _NO_SANDBOX_ENV,
        )
        return True
    return False


def _terminate_process_tree(process: _Process | None) -> None:
    _proc.terminate_tree(process)


def _kill_process_tree(process: _Process | None) -> None:
    _proc.kill_tree(process)


@contextmanager
def _unset_env_var(name: str) -> Iterator[None]:
    """
    Temporarily remove an env var from ``os.environ`` for the duration of
    the ``with`` block, then restore it (or leave it absent if it was not
    set before).

    Used around the claude-cli subprocess spawn to strip ``CLAUDECODE``
    when our own Python process is itself running under Claude Code — the
    child cli otherwise reports a "nested session" error. The SDK builds
    the child env as ``{**os.environ, **options.env, ...}``, so the only
    way to *remove* (not just override with ``""``) a key is to unset it
    in ``os.environ`` during the spawn.

    :param name: Env var name to remove for the block, e.g. ``"CLAUDECODE"``.
    :yields: Nothing; restores ``os.environ[name]`` on exit if it was set.
    """
    previous = os.environ.pop(name, None)
    try:
        yield
    finally:
        if previous is not None:
            os.environ[name] = previous


_CLOSE_ATTR: str = "close"
_TRANSPORT_ATTR: str = "transport"
_ACLOSE_ATTR: str = "aclose"


def _call_optional_method(obj: Any, name: str) -> None:  # type: ignore[explicit-any]
    """Call ``obj.<name>()`` if it exists and is callable, swallowing errors.

    Uses a runtime attribute name so this stays out of the
    ``getattr(..., "<literal>", ...)`` lint's crosshairs while still giving
    mypy a known shape (``Any`` at the boundary — the caller's concrete
    types don't declare the sync ``close`` hook we probe here).
    """
    method = getattr(obj, name, None)
    if callable(method):
        with suppress(Exception):
            method()


def _best_effort_close(resource: _Stream | _Process) -> None:
    """Invoke a best-effort synchronous close on an SDK-internal handle.

    The current SDK exposes ``aclose`` (async) on streams and a no-``close``
    anyio ``Process``; older revs and test doubles may still ship a sync
    ``close`` method. We probe for it via ``hasattr``-style helpers and
    swallow any failures — this runs only on the force-close teardown path
    where the alternative is leaking the handle.
    """
    _call_optional_method(resource, _CLOSE_ATTR)
    transport_obj = getattr(resource, _TRANSPORT_ATTR, None)
    if transport_obj is not None:
        _call_optional_method(transport_obj, _CLOSE_ATTR)


# Default model for the Databricks-profile gateway path (no gateway base URL
# supplied directly), used when no spec/cfg model is set. On the ucode-cached
# path the Omnigent producer resolves the model instead (see workflow.py).
_CLAUDE_API_KEY_HELPER_ENV_KEY = "OMNIGENT_CLAUDE_API_KEY_HELPER"


class _ManagedMcpRelay:
    """Omnigent's tools served to one CLI through the ``omnigent`` entry in ``managed-mcp.json``.

    Claude Code refuses the in-process SDK server while that file exists, so the CLI
    launches the shared ``serve-mcp`` relay itself and finds its bridge through ``env``.
    Its control socket gets a private directory, which a sandbox can grant on its own.
    """

    def __init__(
        self, tools: list[ToolSpec], tool_executor: ToolExecutor, loop: asyncio.AbstractEventLoop
    ) -> None:
        from omnigent.harnesses.claude_native.bridge import (
            managed_mcp_relay_env,
            prepare_acp_mcp_bridge_dir,
            prepare_relay_socket_dir,
            start_tool_relay,
        )

        self._bridge_dir = prepare_acp_mcp_bridge_dir()
        # Windows control servers listen on loopback TCP instead of a socket file.
        self._socket_dir: pathlib.Path | None = None
        try:
            if os.name != "nt":
                self._socket_dir = prepare_relay_socket_dir()
            self._relay = start_tool_relay(
                bridge_dir=self._bridge_dir,
                tools=list(tools),
                tool_executor=tool_executor,
                loop=loop,
            )
        except BaseException:
            self._remove_dirs()
            raise
        self.env = managed_mcp_relay_env(self._bridge_dir, socket_dir=self._socket_dir)

    @property
    def bridge_dir(self) -> pathlib.Path:
        """The private directory this relay's ``serve-mcp`` reads and writes."""
        return self._bridge_dir

    @property
    def socket_dir(self) -> pathlib.Path | None:
        """The private directory for ``serve-mcp``'s control socket, if it uses one."""
        return self._socket_dir

    def close(self) -> None:
        """Stop the relay and remove its directories."""
        try:
            self._relay.close()
        finally:
            self._remove_dirs()

    def _remove_dirs(self) -> None:
        shutil.rmtree(self._bridge_dir, ignore_errors=True)
        if self._socket_dir is not None:
            shutil.rmtree(self._socket_dir, ignore_errors=True)


@dataclass
class _ClaudeClientState:
    client: _ClaudeClient
    model: str | None
    runtime_connection: ExecutorRuntimeConnection | None = field(default=None, kw_only=True)
    static_key_file: PrivateStaticKeyFile | None = None
    settings_file: pathlib.Path | None = None
    loop: asyncio.AbstractEventLoop | None = None
    task: asyncio.Task[None] | None = None
    effort: str | None = None
    transcript: ClaudeCompactionTranscript = field(default_factory=ClaudeCompactionTranscript)
    # Host-reported account state of each Claude MCP server when last checked.
    mcp_auth: dict[str, str] = field(default_factory=dict)
    # A status or reconnect request from the /mcp panel timed out, so the CLI may
    # still be busy with it and would hold the next prompt.
    mcp_control_timed_out: bool = False
    # The CLI answers MCP control requests one at a time; the panel and turn-start
    # reconnects take turns rather than queue behind each other's budgets.
    mcp_control_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Serves Omnigent's tools to this client's CLI under an enterprise MCP config.
    mcp_relay: _ManagedMcpRelay | None = None
    # This client's own sandbox launcher, which exposes the managed config and its relay.
    cli_launcher: str | None = None
    # Set once the current query has been interrupted; cleared when the next query starts.
    interrupted: bool = False
    # Whether the next query must carry the runner's interruption marker.
    interruption_marker_pending: bool = False
    # Last measured window fill, reported again for a turn whose provider gives
    # only a multi-call total, which is not a context measurement.
    last_context_tokens: int | None = None
    # Ends safety-check backoffs at once: set on interrupt or when retries run out.
    interrupt_requested: asyncio.Event = field(default_factory=asyncio.Event)
    # Retries granted this query while auto mode's safety check was unavailable.
    safety_check_retries: int = 0
    # The current retry round: the model step (message id) it began in and the loop
    # time its backoff ends. Calls of that step, or denied before then, join it.
    safety_check_round_step: str | None = None
    # The call that opened the round, to learn its step if the hook ran first.
    safety_check_round_call: str | None = None
    safety_check_backoff_until: float = 0.0
    # Model step (message id) of each tool call of this query still awaiting a result.
    safety_check_calls: dict[str, str | None] = field(default_factory=dict)
    # Keys of calls denied because the safety check was unavailable.
    safety_check_denied_keys: set[str] = field(default_factory=set)
    # Calls already granted a retry; a repeat denial of one never joins a round.
    safety_check_retried_ids: set[str] = field(default_factory=set)
    # Why the query was stopped after the safety-check retries ran out.
    safety_check_failure: str | None = None


def _safety_check_error(
    failure: str,
    usage: ExecutorUsage | None,
    runtime_connection: ExecutorRuntimeConnection | None,
) -> ExecutorError:
    """The turn's error once safety-check retries ran out and its query was stopped."""
    return ExecutorError(
        message=failure,
        usage=usage,
        code=CLAUDE_SAFETY_CHECK_UNAVAILABLE_CODE,
        title=CLAUDE_SAFETY_CHECK_UNAVAILABLE_TITLE,
        remediation='Send another message, such as "continue", to retry the call.',
        runtime_connection=runtime_connection,
        preserve_session=True,
    )


def _tool_call_key(tool_name: str, tool_input: object) -> str:
    """Identify a tool call by a digest of its name and input."""
    encoded = json.dumps([tool_name, tool_input], sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _recording_consents(
    gate: Callable[[str, ToolArgs, object], Awaitable[object]], consents: _RelayConsents
) -> Callable[[str, ToolArgs, object], Awaitable[object]]:
    """Wrap the CLI's permission gate so the relay honours what it approved."""
    from claude_agent_sdk import PermissionResultAllow

    async def can_use_tool(tool_name: str, tool_input: ToolArgs, perm_ctx: object) -> object:
        verdict = await gate(tool_name, tool_input, perm_ctx)
        if tool_name.startswith(_OMNIGENT_MCP_PREFIX) and isinstance(
            verdict, PermissionResultAllow
        ):
            consents.record(tool_name.removeprefix(_OMNIGENT_MCP_PREFIX), tool_input)
        return verdict

    return can_use_tool


async def _close_managed_mcp_relay(state: _ClaudeClientState) -> None:
    """Release a gone CLI's auxiliary resources; relay shutdown blocks briefly."""
    relay, launcher = state.mcp_relay, state.cli_launcher
    key_file, state.static_key_file = state.static_key_file, None
    settings_file, state.settings_file = state.settings_file, None
    state.mcp_relay = state.cli_launcher = None
    try:
        if key_file is not None:
            key_file.close()
    finally:
        await asyncio.to_thread(_release_client_cli, relay, launcher, settings_file)


def _release_client_cli(
    relay: _ManagedMcpRelay | None,
    launcher: str | None,
    settings_file: pathlib.Path | None = None,
) -> None:
    try:
        if relay is not None:
            relay.close()
    finally:
        try:
            if launcher is not None:
                with suppress(OSError):
                    os.unlink(launcher)
        finally:
            if settings_file is not None:
                with suppress(OSError):
                    settings_file.unlink(missing_ok=True)


def _claude_mcp_auth_statuses() -> dict[str, str]:
    """The host sign-in manager's account state for each Claude MCP server, by name."""
    try:
        from omnigent.host.mcp_inventory import read_auth_status_overlay

        overlay = read_auth_status_overlay(pathlib.Path.home())
    except Exception:
        logger.warning("Reading MCP auth status failed", exc_info=True)
        return {}
    return {
        name: fields["auth_status"]
        for (harness, name), fields in overlay.items()
        if harness == "claude"
    }


def _inventory_mcp_server_name(live_name: str) -> str:
    """The host inventory's name for a server; the CLI adds ``plugin:<plugin>:`` to plugin ones."""
    prefix, plugin_sep, rest = live_name.partition(":")
    if prefix == "plugin" and plugin_sep:
        _plugin, server_sep, server = rest.partition(":")
        if server_sep and server:
            return server
    return live_name


# Omnigent's own tool server, which the /mcp panel does not list.
_OMNIGENT_MCP_SERVER_NAME = "omnigent"

_MCP_BUSY_COMPACT_MESSAGE = (
    "Claude Code is still busy with an MCP request that timed out, so it can't compact now. "
    "Send a message to restart it, then run /compact again."
)


def _live_mcp_statuses(response: Mapping[str, object]) -> list[LiveMcpServerStatus]:
    """The CLI's MCP connections from a ``get_mcp_status`` response, without Omnigent's own."""
    statuses: list[LiveMcpServerStatus] = []
    servers = response.get("mcpServers")
    for server in servers if isinstance(servers, list) else []:
        if not isinstance(server, Mapping):
            continue
        name, status = server.get("name"), server.get("status")
        if not isinstance(name, str) or not isinstance(status, str):
            continue
        if name == _OMNIGENT_MCP_SERVER_NAME:
            continue
        error, scope = server.get("error"), server.get("scope")
        statuses.append(
            LiveMcpServerStatus(
                name=name,
                status=status,
                error=error if isinstance(error, str) and error else None,
                scope=scope if isinstance(scope, str) and scope else None,
            )
        )
    return statuses


async def _reconnect_failed_mcp_servers(client: _ClaudeClient, names: set[str]) -> set[str]:
    """Reconnect the named servers the CLI reports failed; return those to check again.

    :raises TimeoutError: The CLI did not answer in time and is still busy with the request.
    """
    try:
        response = await asyncio.wait_for(
            client.get_mcp_status(), timeout=_MCP_STATUS_TIMEOUT_SECONDS
        )
    except TimeoutError:
        raise
    except Exception:
        logger.warning("Reading MCP status before reconnect failed", exc_info=True)
        return names
    retry: set[str] = set()
    # (live CLI name, host inventory name) of each server to reconnect.
    failed: list[tuple[str, str]] = []
    servers = response.get("mcpServers")
    for server in servers if isinstance(servers, list) else []:
        live_name = server.get("name") if isinstance(server, Mapping) else None
        if not isinstance(live_name, str):
            continue
        name = _inventory_mcp_server_name(live_name)
        if name not in names:
            continue
        status = server.get("status")
        if status == "pending":
            retry.add(name)
        elif status in ("failed", "needs-auth"):
            failed.append((live_name, name))

    # The CLI handles control requests one at a time, so the reconnects share one budget.
    async with asyncio.timeout(_MCP_RECONNECT_TIMEOUT_SECONDS):
        for live_name, name in failed:
            try:
                await client.reconnect_mcp_server(live_name)
            except Exception:
                logger.warning("Reconnecting MCP server %r failed", live_name, exc_info=True)
                retry.add(name)
    return retry


@dataclass
class PreparedClaudeCli:
    """Result of wrapping the Claude CLI in an Omnigent sandbox.

    :param cli_path: Path the SDK should exec for the Claude CLI.  May be the
        original system CLI or a generated wrapper script that applies the
        sandbox before exec-ing the real binary.  ``None`` when no CLI is
        available (no system ``claude`` on PATH).
    :param enable_native_tools: Whether the OS environment permits native tools.
        A requested sandbox must be applied successfully before returning.
    """

    cli_path: str | None
    enable_native_tools: bool
    # Policy the wrapper applies; a CLI needing extra grants gets its own launcher from it.
    sandbox: SandboxPolicy | None = None
    cwd: str | None = None
    sandboxed: bool = False
    _owned_launcher: pathlib.Path | None = None
    _egress_handle: EgressProxyHandle | None = None
    _runtime_tmpdir: pathlib.Path | None = None
    model_access: ClaudeModelAccess | None = None
    plugin_dir: pathlib.Path | None = None

    def settings_for_cli(self, settings: str | None) -> str | None:
        """Deliver proxy access through a private file read after CLI startup."""
        handle = self._egress_handle
        if handle is None or handle.auth_token is None:
            return settings
        if self._runtime_tmpdir is None:
            raise OSError("Authenticated Claude relay requires private runtime settings")
        payload = json.loads(settings) if settings is not None else {}
        proxy_env: dict[str, str] = {}
        apply_egress_env(
            proxy_env,
            relay_port=handle.relay_port,
            ca_bundle_path=handle.ca_bundle_path,
            auth_token=handle.auth_token,
        )
        payload["env"] = {**payload.get("env", {}), **proxy_env}
        with tempfile.NamedTemporaryFile(
            mode="w",
            prefix="cli-settings-",
            suffix=".json",
            dir=self._runtime_tmpdir,
            delete=False,
        ) as output:
            json.dump(payload, output)
        return output.name

    def close(self) -> None:
        """Release the launcher and its parent-owned network proxy."""
        launcher, self._owned_launcher = self._owned_launcher, None
        if launcher is not None:
            with suppress(OSError):
                launcher.unlink(missing_ok=True)
        handle, self._egress_handle = self._egress_handle, None
        tmpdir, self._runtime_tmpdir = self._runtime_tmpdir, None
        try:
            if handle is not None:
                handle.stop()
        finally:
            cleanup_private_tmpdir(tmpdir)


def _ensure_sdk() -> ModuleType:
    """Import and return the claude_agent_sdk module, raising a clear error if missing."""
    try:
        import claude_agent_sdk

        return claude_agent_sdk
    except ImportError as exc:
        raise ImportError(
            "ClaudeSDKExecutor requires the 'claude-agent-sdk' package. "
            "Install it with: pip install claude-agent-sdk"
        ) from exc


# Tools of the in-process ``omnigent`` MCP server; only these come back through
# ``_stable_tool_executor``. Every other tool (Claude Code's ``Skill`` and
# ``ToolSearch``, or a user-configured MCP server) runs inside the CLI.
_OMNIGENT_MCP_PREFIX = "mcp__omnigent__"


class _RelayConsents:
    """Omnigent tool calls the CLI's permission gate approved, each honoured once.

    The managed relay accepts any caller holding its token, which anything in the
    CLI's sandbox can read, so it asks consent for a call the gate did not approve.
    A call the gate approved is not asked about again. An approval unused for
    :attr:`TTL_S` lapses.
    """

    TTL_S = 300.0

    def __init__(self) -> None:
        self._approved: list[tuple[str, str, float]] = []

    @staticmethod
    def _key(arguments: Mapping[str, object]) -> str:
        return json.dumps(arguments, sort_keys=True, default=str)

    def record(self, tool_name: str, arguments: Mapping[str, object]) -> None:
        """Remember that the gate approved ``tool_name`` with ``arguments``."""
        self._approved.append((tool_name, self._key(arguments), time.monotonic()))

    def discard(self, tool_name: str) -> None:
        """Forget this key's approvals and prune expired entries."""
        now = time.monotonic()
        self._approved = [
            item for item in self._approved if item[0] != tool_name and now - item[2] < self.TTL_S
        ]

    def consume(self, tool_name: str, arguments: Mapping[str, object]) -> bool:
        """Use up one approval for this exact call; ``False`` when there is none."""
        now = time.monotonic()
        self._approved = [item for item in self._approved if now - item[2] < self.TTL_S]
        key = self._key(arguments)
        for index, (name, approved_key, _at) in enumerate(self._approved):
            if name == tool_name and approved_key == key:
                del self._approved[index]
                return True
        return False


def _tool_call_metadata(tool_block: _ToolUseBlockObj) -> dict[str, object]:
    """Metadata for a ``ToolCallRequest``: its ``call_id``, and whether the CLI runs it.

    A call the CLI runs itself is marked ``internally_executed`` so the
    executor adapter keeps its id out of the dispatch-correlation queue.
    Otherwise the id is never consumed, and every later Omnigent tool
    dispatch in the turn pairs with the previous call's id, which records
    each call twice under mismatched ids.
    """
    return {
        "call_id": tool_block.id,
        "internally_executed": not tool_block.name.startswith(_OMNIGENT_MCP_PREFIX),
    }


def _mark_mcp_error(response: McpResponse) -> McpResponse:
    """Flag an SDK MCP handler response as a tool error, in both spellings.

    ``claude_agent_sdk.create_sdk_mcp_server`` builds the wire result from the
    handler's snake_case ``is_error`` only (``CallToolResult(isError=
    result.get("is_error", False))``), so a response carrying just ``isError``
    reaches the model as a success. ``isError`` is kept for native MCP
    clients and existing readers of these dicts.
    """
    response["is_error"] = True
    response["isError"] = True
    return response


def _build_mcp_tools(
    tool_schemas: list[ToolSpec],
    tool_executor: ToolExecutor | None,
) -> list[SdkMcpTool]:
    """Build SdkMcpTool objects from Omnigent tool schemas.

    Each tool is backed by a handler that calls the Omnigent tool_executor
    callback, which routes through the Session's tool registry (and thus
    respects policies, history recording, etc.).
    """
    sdk = cast(_ClaudeSDK, _ensure_sdk())

    mcp_tools: list[SdkMcpTool] = []
    for schema in tool_schemas:
        raw_name = schema.get("name")
        raw_desc = schema.get("description")
        # ``sdk.tool()`` requires ``str`` for name/description — the SDK
        # itself does not accept ``None``. Omnigent tool schemas always
        # carry a ``name`` (see ``Tool.tool_schema``); fall back to ``""``
        # only for the description, which is legitimately optional.
        tname: str = raw_name if isinstance(raw_name, str) else ""
        tdesc: str = raw_desc if isinstance(raw_desc, str) else ""
        tparams = schema.get("parameters", {"type": "object", "properties": {}})

        def _make_handler(tool_name: str) -> Callable[[ToolArgs], Awaitable[McpResponse]]:
            async def handler(args: ToolArgs) -> McpResponse:
                if tool_executor is None:
                    return _mark_mcp_error(
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json_dumps_transport_safe(
                                        {"error": f"No tool executor for '{tool_name}'"}
                                    ),
                                }
                            ],
                        }
                    )
                try:
                    # ``tool_executor`` is declared as ``Awaitable[ToolResult]``
                    # so we always await. The isinstance guard below preserves
                    # the pre-refactor safety net for unexpected non-dict
                    # runtime returns without confusing the type checker.
                    raw = await tool_executor(tool_name, args)
                    result: ToolResult = raw if isinstance(raw, dict) else {"result": raw}
                    image_result = decode_mcp_image_result(result)
                    if image_result is not None:
                        response: McpResponse = image_result.to_mcp()
                        # The SDK server reads snake_case; native MCP clients use isError.
                        response["is_error"] = image_result.is_error
                        return response
                    response = {
                        "content": [{"type": "text", "text": json_dumps_transport_safe(result)}],
                    }
                    if result.get("blocked") is True or (
                        "error" in result and result.get("error")
                    ):
                        return _mark_mcp_error(response)
                    return response
                except Exception as exc:  # noqa: BLE001 — tool handler converts any error to MCP error response
                    return _mark_mcp_error(
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json_dumps_transport_safe({"error": str(exc)}),
                                }
                            ],
                        }
                    )

            return handler

        decorated = sdk.tool(tname, tdesc, tparams)(_make_handler(tname))
        mcp_tools.append(decorated)
    return mcp_tools


def _augment_system_prompt_for_omnigent_mcp_tools(
    system_prompt: str,
    tool_schemas: list[ToolSpec],
    *,
    managed_entry: bool = False,
) -> str:
    """
    Add Claude SDK-specific MCP tool-name guidance to the system prompt.

    Omnigent schemas use bare names such as ``sys_session_send``. The
    Claude SDK exposes tools from our in-process MCP server to the model
    as ``mcp__omnigent__<bare_name>``. Bundled agent prompts and skills use
    bare names because other executors call those directly, so the SDK needs
    a bridge note to stop the model from trying a non-existent bare tool first.

    With ``managed_entry`` the tools come from the ``omnigent`` entry in
    ``managed-mcp.json``, which managed policy Omnigent can't read may still drop,
    so the note says what a missing tool means.
    """
    tool_names = [
        name for schema in tool_schemas if isinstance((name := schema.get("name")), str) and name
    ]
    if not tool_names:
        return system_prompt

    examples = [
        name
        for name in ("sys_session_rename", "sys_session_send", "sys_session_create")
        if name in tool_names
    ]
    if examples:
        example_text = "; ".join(
            f"use `mcp__omnigent__{name}` when instructions say `{name}`" for name in examples
        )
        note = (
            "Claude SDK tool naming: Omnigent tools are exposed as MCP tools. "
            f"{example_text}. For any other Omnigent tool, use "
            "`mcp__omnigent__<tool_name>` rather than the bare name."
        )
    else:
        note = (
            "Claude SDK tool naming: Omnigent tools are exposed as MCP tools. "
            "When instructions mention a bare Omnigent tool name, invoke "
            "`mcp__omnigent__<tool_name>` rather than the bare name."
        )
    if managed_entry:
        note += (
            " They come from your organization's managed `omnigent` MCP server; "
            "if no `mcp__omnigent__` tool is available, that server did not load in "
            "this session, so say so instead of retrying."
        )

    if not system_prompt:
        return note
    return f"{system_prompt.rstrip()}\n\n{note}"


def _find_system_claude() -> str | None:
    """Find a system-installed ``claude`` CLI binary.

    Resolves via the ``OMNIGENT_CLAUDE_PATH`` override, then ``PATH``, then
    common global install dirs — so an nvm/npm-installed claude off the host
    daemon's frozen ``PATH`` is still found. Prefers the system install over
    the SDK's bundled CLI because the bundled version may be older and send
    beta flags the Databricks gateway doesn't support. Returns the absolute
    path, or ``None`` if not found.
    """
    return resolve_cli_binary("claude", env_var=_CLAUDE_PATH_ENV)


def _find_bundled_claude() -> str | None:
    """Resolve the SDK's bundled executable before applying containment."""
    sdk = _ensure_sdk()
    if sdk.__file__ is None:
        return None
    name = "claude.exe" if os.name == "nt" else "claude"
    path = pathlib.Path(sdk.__file__).parent / "_bundled" / name
    return str(path) if path.is_file() else None


# DATABRICKS-PATCH(claude-sdk-live-model-discovery)
def _resolve_databricks_claude_model(profile: str | None) -> str:
    """Resolve the launch model from what the workspace serves.

    The bundled MLflow catalog is a third-party listing whose Databricks ids use
    the legacy ``databricks-`` spelling the gateway now answers with ``501 … Use
    Unity Catalog model services (v3)``. Resolve from the live Unity Catalog
    listing as claude-native does, using the catalog only if discovery fails.

    :param profile: Databricks CLI profile backing the gateway.
    :returns: The model id to launch on.
    """
    try:
        from omnigent.models.databricks_model_discovery import discover_databricks_claude_catalog
        from omnigent.runtime.credentials.databricks import resolve_databricks_workspace

        creds = resolve_databricks_workspace(profile)
        families = discover_databricks_claude_catalog(creds.host, creds.token).families
        # The precedence claude-native itself falls back to.
        for tier in ("opus", "sonnet", "haiku", "fable"):
            servable = families.get(tier)
            if servable:
                logger.warning(
                    "claude-sdk: no model pinned for this session; resolved %r "
                    "from the %r workspace catalog (%s precedence). Pin a model "
                    "in the agent spec or dispatch to control which endpoint "
                    "is billed.",
                    servable,
                    profile or "DEFAULT",
                    " > ".join(("opus", "sonnet", "haiku", "fable")),
                )
                return servable
    except Exception:  # the bundled catalog is the last resort
        logger.warning(
            "claude-sdk: live Databricks model discovery failed for profile %r; "
            "falling back to the bundled catalog",
            profile,
            exc_info=True,
        )
    else:
        raise model_catalog.ModelResolutionError(
            f"Databricks profile {profile or 'DEFAULT'!r} exposes no Claude model services. "
            "Configure an explicit model or ask a workspace admin to grant access."
        )
    resolved = model_catalog.resolve_catalog_model("databricks", family="claude").model_id
    logger.warning(
        "claude-sdk: no model pinned for this session; resolved %r from the "
        "bundled catalog. Pin a model in the agent spec or dispatch to "
        "control which endpoint is billed.",
        resolved,
    )
    return resolved


class _GatewayModelVocabulary(NamedTuple):
    """How a gateway's served ids map onto Claude Code's model vocabulary.

    :param alias_pins: ``{env_var: served_id}`` pinning each family alias.
    :param model_overrides: ``{canonical_id: served_id}`` rewrites for the ids
        Claude Code names itself.
    """

    alias_pins: dict[str, str]
    model_overrides: dict[str, str]


_EMPTY_GATEWAY_VOCABULARY = _GatewayModelVocabulary(alias_pins={}, model_overrides={})


def _gateway_model_vocabulary(
    base_url: str, auth_command: str | None, api_key: str | None = None
) -> _GatewayModelVocabulary:
    """Read Claude Code's model vocabulary off a gateway's model listing.

    Claude Code resolves a family alias — ``opus`` / ``sonnet`` / ``haiku`` /
    ``fable`` — through ``ANTHROPIC_DEFAULT_<FAMILY>_MODEL``, and every alias
    surface speaks them: the refusal-fallback (a flagged message re-issues on
    Opus), ``/model``, ``Agent``-tool spawns. Unpinned, an alias resolves to a
    canonical vendor id (``claude-opus-4-8``). A gateway that serves Claude under
    its own ids (``databricks-claude-opus-4-8``) rejects that with
    ``model_not_found``, and a refusal-fallback then kills the whole turn. List
    what the gateway serves and pin each alias to it.

    Claude Code reaches a model two ways, and a gateway with its own ids
    breaks both. Through a family alias — ``opus`` / ``sonnet`` / ``haiku`` /
    ``fable``, resolved via ``ANTHROPIC_DEFAULT_<FAMILY>_MODEL`` and spoken by
    ``/model`` and ``Agent``-tool spawns — which resolves to a canonical vendor
    id when unpinned. And by naming a canonical id itself: the refusal-fallback
    re-issues a safeguard-flagged turn on a model from a route table internal
    to the CLI. Either way the gateway answers ``model_not_found`` and the turn
    dies. One listing answers both: pin the aliases, and hand Claude Code the
    canonical-to-served rewrites for the ids it names on its own.

    :param base_url: The gateway's ``ANTHROPIC_BASE_URL``.
    :param auth_command: The gateway ``apiKeyHelper`` command; minted into the
        bearer the listing is fetched with.
    :param api_key: Optional literal key from the Windows static-key helper.
        When provided, gateway discovery uses it instead of the helper command.
    :returns: The pins and rewrites the listing supports. Empty — leaving
        today's behavior — when the gateway lists no Claude models or the
        listing cannot be fetched.
    """
    from omnigent.onboarding.provider_config import ANTHROPIC_FAMILY, GATEWAY_KIND

    provider = model_catalog.ResolvedModelProvider(
        kind=GATEWAY_KIND,
        family=ANTHROPIC_FAMILY,
        base_url=base_url,
        api_key=api_key or None,
        auth_command=None if api_key else auth_command,
        detail="claude-sdk gateway transport",
    )
    try:
        listing = model_catalog.listing_for_provider(provider)
    except Exception:  # best-effort; unpinned aliases are the safe default
        logger.warning(
            "claude-sdk: could not list the gateway's models; leaving "
            "ANTHROPIC_DEFAULT_*_MODEL and modelOverrides unset",
            exc_info=True,
        )
        return _EMPTY_GATEWAY_VOCABULARY
    served = [entry.id for entry in listing.models if entry.family == "claude"]
    return _GatewayModelVocabulary(
        alias_pins={
            ALIAS_MODEL_ENV_VARS[alias]: model_id
            for alias, model_id in served_alias_pins(served).items()
        },
        model_overrides=served_canonical_overrides(served),
    )


def _init_mcp_server_names(data: Mapping[str, object]) -> tuple[str, ...]:
    """Extract valid server names from an SDK init event."""
    servers = data.get("mcp_servers", [])
    if not isinstance(servers, list):
        return ()
    return tuple(
        row["name"]
        for row in servers
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    )


def _claude_settings_payload(
    api_key_helper: str | None,
    model_overrides: dict[str, str],
    *,
    disable_claude_ai_connectors: bool = False,
) -> str:
    """Serialize the invocation-local settings Claude Code launches with.

    :param api_key_helper: The gateway ``apiKeyHelper`` command, or ``None``.
    :param model_overrides: Canonical-to-served model id rewrites.
    :param disable_claude_ai_connectors: Stop the CLI from auto-fetching the
        logged-in account's claude.ai MCP connectors.
    :returns: Compact JSON for ``ClaudeAgentOptions.settings``. Always carries
        ``autoCompactEnabled`` so a full context compacts instead of refusing turns.
    """
    # Unattended sessions never type /compact, and a user's autoCompactEnabled: false
    # would otherwise be read from their own settings files. Mirrors the native launch.
    settings: dict[str, Any] = {"autoCompactEnabled": True}
    if api_key_helper:
        settings["apiKeyHelper"] = api_key_helper
    if model_overrides:
        settings["modelOverrides"] = model_overrides
    if disable_claude_ai_connectors:
        settings["disableClaudeAiConnectors"] = True
    return json.dumps(settings, separators=(",", ":"))


# The helper carries only a path; the client owns the private credential file.
_STATIC_API_KEY_HELPER_CODE = (
    "import base64,pathlib,sys;sys.stdout.buffer.write("
    "pathlib.Path(base64.b64decode(sys.argv[1]).decode()).read_bytes())"
)

# Characters that would be reinterpreted by cmd.exe (``%`` / ``!`` expansion)
# or by POSIX sh (``$`` / backtick / backslash-escape) inside double quotes.
_UNSAFE_HELPER_PATH_CHARS = frozenset('"%!$`\n\r')


def _windows_static_key_helper_command(
    python_executable: str | None, key_path: pathlib.Path
) -> str | None:
    """Build a Windows helper whose only operand encodes the private file path.

    :param python_executable: Interpreter path; shell-expanding paths are rejected.
    :param key_path: Client-owned credential file, never the credential itself.
    :returns: A command carrying only code and a path, or None for an unsafe interpreter.
    """
    if not python_executable:
        return None
    if any(ch in _UNSAFE_HELPER_PATH_CHARS for ch in python_executable):
        return None
    if "\\\\" in python_executable:
        return None
    encoded_path = base64.b64encode(str(key_path).encode("utf-8")).decode("ascii")
    return f'"{python_executable}" -I -S -c "{_STATIC_API_KEY_HELPER_CODE}" {encoded_path}'


def _platform_safe_api_key_helper(
    command: str | None,
    *,
    is_windows: bool | None = None,
    python_executable: str | None = None,
) -> tuple[str | None, str | None]:
    """Defer supported Windows static helpers until their client owns a key file.

    :param command: Generated static helper or a dynamic command.
    :param is_windows: Platform override for tests.
    :param python_executable: Interpreter override for tests.
    :returns: Unchanged command, or (None, static key) for deferred setup.
    """
    windows = IS_WINDOWS if is_windows is None else is_windows
    if not windows or not command:
        return command, None
    secret = _static_printf_secret(command)
    if secret is None:
        return command, None
    interpreter = sys.executable if python_executable is None else python_executable
    if _windows_static_key_helper_command(interpreter, pathlib.Path("key")) is None:
        raise RuntimeError(
            "Claude SDK static API-key helper needs a safe Python interpreter path on Windows"
        )
    return None, secret


def _claude_user_settings_env(cwd: str | None = None) -> dict[str, str]:
    """Read the ``env`` block of Claude Code's user ``settings.json``.

    The file is located by
    :func:`omnigent.onboarding.ambient.read_claude_user_settings_with_sources`.

    :param cwd: The CLI's working directory, e.g. ``"/home/user/repo"``;
        ``None`` means this process's working directory.
    :returns: The string-valued entries, e.g.
        ``{"ANTHROPIC_BEDROCK_BASE_URL": "https://gateway.example"}``; empty
        when the file is missing, unreadable, or has no ``env`` object.
    """
    env, _, _ = _claude_user_settings_env_with_sources(cwd)
    return env


def _claude_user_settings_env_with_sources(
    cwd: str | None = None,
) -> tuple[dict[str, str], tuple[pathlib.Path, ...], bool]:
    """Keep settings provenance and helper selection with environment values."""
    from omnigent.onboarding.ambient import read_claude_user_settings_with_sources

    settings, sources = read_claude_user_settings_with_sources(cwd)
    env = settings.get("env") if settings is not None else None
    has_api_key_helper = bool(settings.get("apiKeyHelper")) if settings is not None else False
    if not isinstance(env, dict):
        return {}, sources, has_api_key_helper
    return (
        {
            key: value
            for key, value in env.items()
            if isinstance(key, str) and isinstance(value, str)
        },
        sources,
        has_api_key_helper,
    )


def _resolve_gateway_env(
    profile: str | None = None,
    *,
    host_override: str | None = None,
    base_url_override: str | None = None,
    auth_command_override: str | None = None,
    auth_refresh_interval_ms: int | None = None,
) -> dict[str, str]:
    """Build Claude Code gateway env from the gateway transport values.

    The vendor-neutral gateway transport is a base URL + a bearer-token
    command + a refresh TTL. When the gateway base URL and auth command are
    supplied directly (the generic-provider producer, or ucode), they are
    used verbatim. When only a Databricks profile is supplied (no override
    values), the Databricks-specific fallback derives both from the profile's
    workspace **host** (see
    :func:`~omnigent.inner.databricks_executor._databricks_gateway_host`).
    Only the host is needed: the bearer token is minted at request time by
    the generated auth command, so OAuth U2M profiles (``auth_type =
    databricks-cli``, no static ``token`` field) resolve too. Returns an
    empty dict if no workspace host can be resolved.

    The bearer token itself is not returned. Claude Code receives an
    invocation-local ``apiKeyHelper`` setting and refresh TTL instead, so
    the CLI can periodically re-run the auth command during long sessions
    instead of inheriting a one-hour token snapshot.

    :param profile: Optional Databricks profile name from
        ``~/.databrickscfg`` (used only on the profile-derivation fallback).
    :param host_override: Gateway workspace host origin, e.g.
        ``"https://example.databricks.com"``. When set, skips
        ``~/.databrickscfg`` host lookup and requires the gateway base URL
        and auth command values.
    :param base_url_override: When set, use this as ``ANTHROPIC_BASE_URL``
        instead of deriving it from the profile host.  Populated from
        ``HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL``.
    :param auth_command_override: Shell command that prints a bearer token,
        e.g. ``"databricks auth token --host ..."`` or ``"printf %s sk-..."``.
    :param auth_refresh_interval_ms: Refresh TTL in milliseconds, e.g.
        ``900000``.
    :returns: Environment values plus an internal apiKeyHelper command
        consumed by :meth:`ClaudeSDKExecutor.run_turn`, or ``{}`` when
        no credentials are available.
    :raises OSError: If a gateway host is present but missing the
        corresponding base URL or auth command.
    """
    host = host_override.rstrip("/") if host_override else None
    generic_provider = (
        host is None and base_url_override is not None and auth_command_override is not None
    )
    if generic_provider:
        # Generic-provider gateway: explicit base_url + auth command,
        # no Databricks host or profile required (e.g. ApiKeyAuth with
        # a mock LLM server URL).
        assert base_url_override is not None and auth_command_override is not None
        base_url = base_url_override
        auth_command = auth_command_override
    elif host is None:
        # Only the workspace host is needed here: the auth command mints the
        # bearer at request time. Resolving the host (rather than a static
        # ``(host, token)`` credential pair) keeps OAuth U2M profiles working
        # — they carry a ``host`` but no ``token`` field, so a token-requiring
        # lookup would fail even though ``databricks auth token`` succeeds.
        # Same derivation the codex gateway path uses.
        try:
            from .databricks_executor import _databricks_gateway_host

            host = _databricks_gateway_host(profile)
        except ImportError:
            host = None

        if not host:
            return {}
        host = host.rstrip("/")
        base_url = (
            base_url_override if base_url_override is not None else f"{host}/ai-gateway/anthropic"
        )
        auth_command = (
            auth_command_override
            if auth_command_override is not None
            else _databricks_claude_auth_command(host, profile)
        )
    else:
        if base_url_override is None:
            raise OSError(
                "ClaudeSDKExecutor(gateway=True) with a gateway workspace host "
                "requires HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL."
            )
        if auth_command_override is None:
            raise OSError(
                "ClaudeSDKExecutor(gateway=True) with a gateway workspace host "
                "requires HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND."
            )
        base_url = base_url_override
        auth_command = auth_command_override

    gateway_env = {
        "ANTHROPIC_BASE_URL": base_url,
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": str(
            auth_refresh_interval_ms or _GATEWAY_AUTH_REFRESH_MS
        ),
        _CLAUDE_API_KEY_HELPER_ENV_KEY: auth_command,
    }
    if not generic_provider:
        gateway_env[_ANTHROPIC_CUSTOM_HEADERS_ENV] = _DATABRICKS_CODING_AGENT_HEADER
    # DATABRICKS-PATCH(claude-sdk-gateway-betas)
    # Blanket-disabling betas makes Claude Code strip `interleaved-thinking`,
    # after which the Databricks gateway rejects the malformed thinking blocks
    # with `400 messages.N.content.0.type: Expected 'thinking'`. claude-native
    # already fixed this by negotiating betas with the gateway instead
    # (`claude_native.py` CLAUDE_CODE_USE_GATEWAY=1); claude-sdk — the harness
    # behind Polly and Debby — never got that change. Scope it to a real
    # Databricks Unity Gateway base URL so a generic gateway (or a mock server)
    # that cannot negotiate betas keeps the original workaround.
    if is_databricks_ai_gateway_url(base_url):
        gateway_env["CLAUDE_CODE_USE_GATEWAY"] = "1"
        # The gateway rejects advisor tools instead of retrying without them.
        gateway_env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] = "1"
        gateway_env[_ANTHROPIC_CUSTOM_HEADERS_ENV] = with_gateway_attribution_lines(
            gateway_env.get(_ANTHROPIC_CUSTOM_HEADERS_ENV),
            CLAUDE_CODE_AGENT,
            via_ug=is_ug_route(base_url),
            client_surface=harness_client_surface(),
        )
    else:
        gateway_env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] = "1"
    return gateway_env


def _databricks_claude_auth_command(host: str, profile: str | None = None) -> str:
    """Return the Databricks CLI ``apiKeyHelper`` command for Claude.

    :param host: Databricks workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param profile: Optional ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
        Preferred over ``--host`` when known; see
        :func:`~omnigent.inner.databricks_executor.databricks_bearer_token_command`,
        which owns the command's shape for every harness.
    :returns: Shell command that prints a bearer token.
    """
    from .databricks_executor import databricks_bearer_token_command

    return databricks_bearer_token_command(host, profile)


def _parse_optional_int(value: str | None) -> int | None:
    """Parse an optional integer env-var value.

    :param value: Raw env-var value, e.g. ``"900000"``.
    :returns: Parsed integer, or ``None`` when unset or invalid.
    """
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        logger.warning("Ignoring invalid integer value %r", value)
        return None


def _claude_internal_write_roots() -> list[pathlib.Path]:
    """Writable roots the Claude CLI needs for its own local session state."""

    roots = [
        pathlib.Path.home() / ".claude" / "backups",
        pathlib.Path.home() / ".claude" / "plugins",
        pathlib.Path.home() / ".claude" / "session-env",
        pathlib.Path.home() / ".claude" / "sessions",
        pathlib.Path.home() / ".npm" / "_logs",
        pathlib.Path(tempfile.gettempdir()) / f"claude-{stable_user_id()}",
    ]
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
    return roots


def _claude_internal_write_files() -> list[pathlib.Path]:
    """Exact files the Claude CLI updates outside its writable roots."""

    # .credentials.json holds the Claude CLI's OAuth token on Linux.
    candidates = [
        pathlib.Path.home() / ".claude.json",
        pathlib.Path.home() / ".claude" / ".credentials.json",
    ]
    return [path for path in candidates if path.exists()]


def _resolve_sandbox_cwd(spec_cwd: str | None, *, selected_cwd: str | None = None) -> pathlib.Path:
    """Resolve the sandbox root, rooting relative paths at the session
    working folder rather than the runner daemon's process cwd.

    A relative ``os_env.cwd`` — notably the default ``"."`` — resolved
    against ``os.getcwd()`` lands on the runner daemon's ``$HOME`` when
    no workspace is selected. That both roots the sandbox at the whole
    home dir and disagrees with the tmux terminal, which uses
    ``OMNIGENT_RUNNER_WORKSPACE``. Prefer that workspace as the base so
    the two agree; fall back to the process cwd only when it is unset.
    A selected session cwd takes precedence. At the runner root, a named
    relative ``spec_cwd`` selects its subdirectory; ``"."`` keeps the session cwd.

    :param spec_cwd: The spec's ``os_env.cwd``, or ``None``.
    :param selected_cwd: The selected session working directory, if any.
    :returns: The resolved, absolute sandbox root.
    """
    base = pathlib.Path(os.environ.get("OMNIGENT_RUNNER_WORKSPACE") or os.getcwd()).resolve(
        strict=False
    )
    path = pathlib.Path(selected_cwd if selected_cwd is not None else spec_cwd or base)
    resolved = (base / path).resolve(strict=False)
    if (
        spec_cwd
        and pathlib.Path(spec_cwd) != pathlib.Path(".")
        and not pathlib.Path(spec_cwd).is_absolute()
        and resolved == base
    ):
        return (base / spec_cwd).resolve(strict=False)
    return resolved


def prepare_claude_cli_path(
    real_cli_path: str | None,
    spec: OSEnvSpec | None,
    *,
    cwd: str | None = None,
    worker_env: MutableMapping[str, str] | None = None,
    bundle_dir: pathlib.Path | None = None,
    agent_name: str | None = None,
    request_body_transform: RequestBodyTransform | None = None,
    model_access: ClaudeModelAccess | None = None,
    databricks_profile: str | None = None,
    user_settings_source_paths: tuple[pathlib.Path, ...] = (),
    user_settings_has_api_key_helper: bool = False,
    response_header_timeout_seconds: float | None = None,
) -> PreparedClaudeCli:
    """Contain the whole Claude CLI when the agent requires a sandbox.

    Skill expansion can execute commands without calling an OS tool, so
    disabling native tools cannot replace process containment. Preparation
    failures must prevent the CLI from starting.

    :param real_cli_path: Absolute path to the system-installed Claude CLI
        binary, or ``None`` when no CLI is available.
    :param spec: The agent's ``os_env`` spec.  Only ``caller_process`` specs
        with a compatible sandbox are eligible for wrapping.
    :param user_settings_source_paths: Original user settings paths read by the parent.
    :returns: A :class:`PreparedClaudeCli` naming the effective CLI path and
        whether native tools should be enabled.
    """

    if spec is None:
        return PreparedClaudeCli(cli_path=real_cli_path, enable_native_tools=False)
    with harness_sandbox_preparation():
        resolved_cwd = _resolve_sandbox_cwd(spec.cwd, selected_cwd=cwd)
        validate_harness_sandbox(
            spec,
            "Claude SDK",
            cwd=resolved_cwd if cwd is not None else None,
            supports_egress_rules=worker_env is not None,
            supports_credential_proxy=worker_env is not None,
        )
        if model_access is not None and worker_env is None:
            raise HarnessSandboxValidationError(
                "Brokered Claude model access requires an owned worker environment",
                reason="model_access",
            )
        sandbox_spec = spec.sandbox or OSEnvSandboxSpec()
        if sandbox_spec.type == "none":
            return PreparedClaudeCli(cli_path=real_cli_path, enable_native_tools=True)
        if real_cli_path is None:
            raise OSError("Claude SDK requires a CLI path to apply the requested sandbox")
        if _sandbox_disabled_by_env():
            raise OSError("OMNIGENT_CLAUDE_SDK_NO_SANDBOX conflicts with the requested sandbox")

        sandbox = resolve_sandbox(spec, resolved_cwd)
        if not sandbox.active:
            raise OSError("The configured Claude sandbox resolved to an inactive policy")

        sandbox = with_additional_read_roots(
            sandbox, [pathlib.Path(__file__).resolve().parents[1]]
        )
        if worker_env is not None:
            parent_env = {**os.environ, **worker_env}
            if "ANTHROPIC_API_KEY" not in worker_env:
                parent_env.pop("ANTHROPIC_API_KEY", None)
            credential_env_names = json.loads(
                parent_env.get("HARNESS_CLAUDE_SDK_CREDENTIAL_ENV_NAMES", "[]")
            )
            if not isinstance(credential_env_names, list) or not all(
                isinstance(name, str) for name in credential_env_names
            ):
                raise ValueError("invalid Claude credential environment metadata")
            if model_access is None:
                model_access = resolve_claude_model_access(
                    parent_env,
                    cwd=resolved_cwd,
                    databricks_profile=databricks_profile,
                    source_paths=user_settings_source_paths,
                    source_env_names=frozenset(credential_env_names),
                    user_settings_has_api_key_helper=user_settings_has_api_key_helper,
                )
            elif user_settings_source_paths:
                model_access = replace(
                    model_access,
                    source_paths=(*model_access.source_paths, *user_settings_source_paths),
                )
            if response_header_timeout_seconds is not None:
                model_access = replace(
                    model_access, response_header_timeout_seconds=response_header_timeout_seconds
                )
            model_access = model_access.with_bundle_sources(bundle_dir)
            sandbox = model_access.protect_sources(sandbox, resolved_cwd)
        else:
            sandbox = with_additional_read_roots(sandbox, _claude_internal_write_roots())
            sandbox = with_additional_write_roots(sandbox, _claude_internal_write_roots())
            sandbox = with_additional_write_files(sandbox, _claude_internal_write_files())
        probe_argv = [sys.executable, "-c", "pass"]
        wrapped_argv = get_backend(sandbox.backend_type).wrap_launcher_argv(
            probe_argv, sandbox, resolved_cwd, target=real_cli_path
        )
        if wrapped_argv == probe_argv:
            raise OSError(
                f"Sandbox backend {sandbox.backend_type!r} cannot contain the Claude CLI"
            )
        egress_rules = list(sandbox_spec.egress_rules or [])
        if egress_rules and worker_env is None:
            raise ValueError("Egress-filtered Claude requires an owned worker environment")
        egress_handle: EgressProxyHandle | None = None
        runtime_tmpdir: pathlib.Path | None = None
        staged_env = dict(worker_env) if worker_env is not None else {}
        allowed_env = clean_agent_env(
            allow_prefixes=("ANTHROPIC_", "CLAUDE_"),
            extra_allowed=declared_passthrough(spec),
        )
        source_env_names: set[str] = set()
        plugin_dir: pathlib.Path | None = None
        try:
            if worker_env is not None:
                runtime_tmpdir = create_private_tmpdir()
                sandbox = with_additional_write_roots(sandbox, [runtime_tmpdir])
                staged_env["CLAUDE_CODE_TMPDIR"] = str(runtime_tmpdir)
                if bundle_dir is not None:
                    plugin_dir = stage_contained_bundle_skills(
                        bundle_dir, runtime_tmpdir / "plugin", agent_name
                    )
                if model_access is not None:
                    home = runtime_tmpdir / "home"
                    (home / ".claude").mkdir(parents=True)
                    credential_value = model_access.worker_environment(staged_env, home)
                    model_access.worker_environment(
                        allowed_env, home, credential_value=credential_value
                    )
            if egress_rules or model_access is not None:
                assert runtime_tmpdir is not None
                from .credential_proxy import prepare_credential_proxy_runtime
                from .os_env import (
                    _build_credential_proxy_parent_env,
                    _write_credential_proxy_files,
                )

                credential_runtime = prepare_credential_proxy_runtime(
                    sandbox.credential_proxy,
                    parent_env=_build_credential_proxy_parent_env(
                        helper_env={**allowed_env, **staged_env},
                        parent_env=os.environ,
                        spec=sandbox.credential_proxy,
                    )
                    if sandbox.credential_proxy is not None
                    else {},
                    sandbox=sandbox,
                    cwd=resolved_cwd,
                )
                staged_env.update(credential_runtime.helper_env_updates)
                if sandbox.credential_proxy is not None:
                    source_env_names = {
                        entry.source.env
                        for entry in sandbox.credential_proxy.entries
                        if entry.source.kind == "env" and entry.source.env
                    } - credential_runtime.helper_env_updates.keys()
                    for name in source_env_names:
                        staged_env.pop(name, None)
                _write_credential_proxy_files(
                    staged_env, credential_runtime.sandbox_files, runtime_tmpdir
                )
                for key in ("ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
                    staged_env.pop(key, None)
                egress_handle = start_egress_proxy(
                    rules=egress_rules,
                    tmpdir=runtime_tmpdir,
                    allow_private_destinations=sandbox_spec.egress_allow_private_destinations,
                    require_auth=True,
                    credential_rewrites=credential_runtime.rewrites,
                    mtls_identities=credential_runtime.mtls_identities,
                    request_body_transform=request_body_transform,
                    model_access=model_access,
                )
                apply_egress_env(
                    staged_env,
                    relay_port=egress_handle.relay_port,
                    ca_bundle_path=egress_handle.ca_bundle_path,
                    auth_token=None,
                )
                sandbox = replace(
                    sandbox,
                    allow_network=False,
                    egress_relay_port=egress_handle.relay_port,
                    egress_socket_path=str(egress_handle.socket_path),
                )
            if worker_env is not None:
                # The SDK adds its identity and cwd after merging options.env.
                names = [
                    *allowed_env,
                    *staged_env,
                    "CLAUDE_CODE_ENTRYPOINT",
                    "CLAUDE_AGENT_SDK_VERSION",
                    "PWD",
                    *ALIAS_MODEL_ENV_VARS.values(),
                ]
                if egress_rules or model_access is not None:
                    names = [
                        name
                        for name in names
                        if name not in {"ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"}
                    ]
                names = [name for name in names if name not in source_env_names]
                sandbox = with_spawn_env_allowlist(sandbox, names)
            launcher = pathlib.Path(
                create_exec_launcher(
                    real_cli_path, sandbox, cwd=str(resolved_cwd), env_overrides=staged_env
                )
                if worker_env is not None
                else create_exec_launcher(real_cli_path, sandbox, cwd=str(resolved_cwd))
            )
            if worker_env is not None:
                worker_env.clear()
                worker_env.update(staged_env)
            return PreparedClaudeCli(
                cli_path=str(launcher),
                cwd=str(resolved_cwd),
                enable_native_tools=True,
                sandbox=sandbox,
                sandboxed=True,
                _owned_launcher=launcher,
                _egress_handle=egress_handle,
                _runtime_tmpdir=runtime_tmpdir,
                model_access=model_access,
                plugin_dir=plugin_dir,
            )
        except BaseException:
            try:
                if egress_handle is not None:
                    with suppress(Exception):
                        egress_handle.stop()
            finally:
                cleanup_private_tmpdir(runtime_tmpdir)
            raise


def prepare_tight_cli_process(
    real_cli_path: str | None,
    *,
    cwd: str | None = None,
) -> PreparedClaudeCli:
    """Wrap the Claude CLI in a tight default sandbox without enabling tools."""

    unwrapped = PreparedClaudeCli(cli_path=real_cli_path, enable_native_tools=False)
    if real_cli_path is None or _sandbox_disabled_by_env():
        return unwrapped

    # Skip silently on non-Linux: the implicit default sandbox here is
    # ``linux_bwrap`` and ``resolve_sandbox`` would raise
    # NotImplementedError / OSError on every macOS / Windows run. The
    # operator's only recourse is to either accept the no-op or
    # set ``os_env.sandbox.type='none'`` explicitly — both
    # already produce the same behavior we land on here, so
    # logging a warning every run is just noise (and breaks
    # tests that assert ``stderr_is_clean``).
    if sys.platform != "linux":
        return unwrapped
    if shutil.which("bwrap") is None:
        logger.warning("Could not apply default local CLI sandbox: bwrap is unavailable")
        return unwrapped

    spec = OSEnvSpec(
        type="caller_process",
        cwd=cwd,
        sandbox=OSEnvSandboxSpec(
            type="linux_bwrap",
            write_paths=[],
            allow_network=True,
        ),
    )
    resolved_cwd = _resolve_sandbox_cwd(cwd)
    sandbox = resolve_sandbox(spec, resolved_cwd)
    if not sandbox.active:
        raise OSError("Default Claude CLI sandbox resolved to an inactive policy")
    sandbox = with_additional_write_roots(sandbox, _claude_internal_write_roots())
    sandbox = with_additional_write_files(sandbox, _claude_internal_write_files())
    try:
        launcher = create_exec_launcher(real_cli_path, sandbox, cwd=str(resolved_cwd))
        return PreparedClaudeCli(
            cli_path=launcher,
            enable_native_tools=False,
            sandbox=sandbox,
            cwd=str(resolved_cwd),
        )
    except OSError as exc:
        if "mutable hard-link alias" in str(exc):
            raise OSError(
                f"Default Claude CLI sandbox startup failed: {exc}. For an older uv tool "
                "install, run 'uv tool upgrade --reinstall --link-mode copy omnigent'."
            ) from exc
        if "unsupported .pth" in str(exc):
            raise OSError(
                f"Default Claude CLI sandbox startup failed: {exc}. Remove the unsupported "
                "Python startup hook."
            ) from exc
        raise


def _claude_managed_config_dirs() -> list[pathlib.Path]:
    """Directories holding the enterprise ``managed-mcp.json`` Claude Code reads.

    Claude Code reads its managed settings, drop-ins and MCP config from that one
    directory, so a sandboxed CLI needs all of it to honour the relay entry's policy.
    """
    from omnigent.onboarding.ambient import claude_code_managed_mcp_paths

    return [path.parent for path in claude_code_managed_mcp_paths() if os.path.exists(path)]


def _validate_claude_managed_config(
    managed_config_dirs: Sequence[pathlib.Path], forbidden_env_names: Collection[str]
) -> None:
    from .claude_model_access import _validate_claude_managed_config as validate

    validate(managed_config_dirs, forbidden_env_names)


def _client_cli_sandbox(
    base: SandboxPolicy,
    *,
    managed_config_dirs: Sequence[pathlib.Path],
    bridge_dir: pathlib.Path | None,
    socket_dir: pathlib.Path | None = None,
) -> SandboxPolicy:
    """The CLI sandbox for one client under an enterprise MCP config.

    Bubblewrap gives the CLI a private ``/tmp`` and a fixed set of ``/etc`` paths, and
    Seatbelt denies writes outside its grants, so the managed config is granted
    read-only and this client's relay bridge and control-socket directory read-write.
    Neither shared root is granted: they hold every other session's relay token and
    socket. A bwrap bind keeps the socket on the host, where it can be reached.
    """
    policy = with_additional_read_roots(base, managed_config_dirs)
    relay_dirs = [path for path in (bridge_dir, socket_dir) if path is not None]
    if relay_dirs:
        policy = with_additional_write_roots(policy, relay_dirs)
    return policy


@dataclass(frozen=True)
class _ResolvedSkills:
    """
    Pair of SDK options derived from a single ``skills_filter``
    value: ``ClaudeAgentOptions.skills`` and
    ``ClaudeAgentOptions.setting_sources``.

    Both are needed because the SDK's ``_apply_skills_defaults``
    auto-defaults ``setting_sources`` to ``["user", "project"]``
    whenever ``skills`` is non-None — including when ``skills=[]``.
    That auto-default loads ``~/.claude/skills/`` and the cwd's
    ancestor ``.claude/skills/`` chain into the system prompt
    listing even when the ``Skill`` tool itself is suppressed.
    Hermetic agents need to explicitly override
    ``setting_sources=[]`` to actually hide host skills from the
    model's view of its own skill listing.

    :param skills: Value for ``ClaudeAgentOptions.skills``:
        ``"all"`` / list of names / empty list for hermetic mode.
    :param setting_sources: Value for
        ``ClaudeAgentOptions.setting_sources``: ``None`` to let
        the SDK pick its default (``["user", "project"]``), or
        an explicit list (e.g. ``[]`` for hermetic mode where we
        don't want any scope-based discovery).
    """

    skills: str | list[str]
    setting_sources: list[str] | None


def _resolve_skills_option(
    skills_filter: str | list[str],
) -> _ResolvedSkills | None:
    """
    Translate the spec's ``skills_filter`` into the pair of SDK
    options ``ClaudeAgentOptions.skills`` and
    ``ClaudeAgentOptions.setting_sources``.

    Three meaningful filter values produce three distinct SDK
    configurations:

    - ``"all"`` → ``skills="all"``, ``setting_sources=None`` (SDK
      auto-defaults to ``["user", "project"]``). All host skills
      from ``~/.claude/skills/`` and ``<cwd>/.claude/skills/``
      (walking up the cwd tree) appear in the model's listing.
    - ``"none"`` → ``skills=[]``, ``setting_sources=[]``. Both
      the ``Skill`` tool listing AND the scope-based discovery
      are suppressed: no host skills appear in the system
      prompt or as invokable. Bundled skills (loaded via
      ``--plugin-dir``) are unaffected by ``setting_sources``
      and remain visible.
    - ``list[str]`` → ``skills=[names]``, ``setting_sources=None``.
      Only the named subset is in the model's listing; the SDK's
      auto-default still loads user and project sources for
      CLAUDE.md and other settings.

    :param skills_filter: ``"all"`` / ``"none"`` / list of skill
        names from :class:`AgentSpec.skills_filter`.
    :returns: The :class:`_ResolvedSkills` pair, or ``None`` when
        *skills_filter* is malformed — the caller falls back to
        ``"all"`` semantics.
    """
    if skills_filter == "all":
        return _ResolvedSkills(skills="all", setting_sources=None)
    if skills_filter == "none":
        # Empty ``skills`` suppresses the listing AND empty
        # ``setting_sources`` skips the SDK's auto-default that
        # would otherwise load ``~/.claude/skills/`` for the
        # system prompt anyway.
        return _ResolvedSkills(skills=[], setting_sources=[])
    if isinstance(skills_filter, list):
        return _ResolvedSkills(skills=list(skills_filter), setting_sources=None)
    return None


@dataclass
class _FrameworkContextReceipt:
    text: str
    attempt_ids: tuple[str, ...]
    injected: bool = False


class ClaudeSDKExecutor(Executor):
    """Execute agent turns using the Claude Agent SDK.

    The SDK runs Claude Code's full agent loop internally.  Omnigent tools
    are registered as MCP tools so the model can call them. Bash is enabled
    for skill execution when the whole CLI is sandboxed. Even without
    ``os_env``, Omnigent tries to place the Claude CLI
    itself in a tight default sandbox on supported Linux hosts.

    Unlike DatabricksExecutor, the SDK manages its own tool-call loop.  This
    executor yields events reconstructed from the SDK message stream:
    - ToolCallRequest for each ToolUseBlock (for history building)
    - TextChunk for streaming text
    - TurnComplete with the final result

    Multi-turn: call ``run_turn()`` repeatedly.  The executor maintains a
    persistent ``ClaudeSDKClient`` that preserves conversation context across
    turns by keeping a live Claude SDK client per Omnigent session.

    Gateway support: pass ``gateway=True`` to route through a vendor-neutral
    gateway (base URL + bearer-token command + model). The Databricks AI
    gateway is one producer of this transport (credentials resolved from
    ~/.databrickscfg via ``databricks_profile``); generic ``key`` / ``gateway``
    providers are another (base URL + auth command supplied directly).
    """

    def __init__(
        self,
        *,
        cwd: str | None = None,
        active_harnesses: Collection[str] | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        permission_mode: str = "auto",
        gateway: bool = False,
        databricks_profile: str | None = None,
        gateway_host: str | None = None,
        base_url_override: str | None = None,
        gateway_auth_command: str | None = None,
        gateway_auth_refresh_interval_ms: str | None = None,
        retry_policy: RetryPolicy | None = None,
        bundle_dir: pathlib.Path | None = None,
        agent_name: str | None = None,
        skills_filter: str | list[str] = "all",
        api_key_helper: str | None = None,
        system_prompt_preset: str | None = None,
        context_window: int | None = None,
    ) -> None:
        """Create a ClaudeSDKExecutor.

        Args:
            cwd: Working directory for Claude Code.
            os_env: When its sandbox is enabled, contain the whole CLI and
                enable Bash for skill execution. A containment failure stops
                startup. If omitted, Omnigent still tries to
                sandbox the Claude CLI process itself on supported Linux
                hosts, but does not enable native OS tools.
            model: Override the model name.
            system_prompt_preset: Set to ``claude_code`` to append agent
                instructions to Claude Code's prompt. Unset preserves the custom prompt.
            context_window: The spec's declared context window in tokens,
                e.g. ``1000000``. Sizes the history a fresh client replays;
                ``None`` resolves the window from the model.
            permission_mode: SDK permission mode (default: auto
                so the agent runs autonomously with background safety checks).
            gateway: If True, route through a vendor-neutral gateway
                (base URL + bearer-token command + model). Enables the
                gateway path regardless of which producer fed it (the
                Databricks Unity Gateway or a generic provider).
            databricks_profile: Databricks-specific config profile from
                ~/.databrickscfg, e.g. ``"<your-profile>"``.  Only used by the
                Databricks producer path (deriving base URL / auth command
                from the profile when ucode did not supply them, and for
                ``databricks auth token`` refresh). ``None`` falls back to the
                SDK's own profile resolution (``DATABRICKS_CONFIG_PROFILE``
                then the first valid section of ``~/.databrickscfg``).
            gateway_host: Gateway workspace host origin, e.g.
                ``"https://example.databricks.com"``.  Set from
                ``HARNESS_CLAUDE_SDK_GATEWAY_HOST`` (written by the AP
                workflow layer). When set, skips profile host lookup and
                requires the gateway base URL and auth command values.
            base_url_override: Override the Anthropic base URL instead of
                constructing it from the Databricks profile host.  Set from
                ``HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL`` (written by the AP
                workflow layer). Required whenever ``gateway_host`` is set.
            gateway_auth_command: Shell command that prints a bearer token,
                e.g.
                ``"databricks auth token --host https://example.databricks.com ..."``
                or ``"printf %s sk-or-..."``. Set from
                ``HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND``.
            gateway_auth_refresh_interval_ms: Refresh TTL as a string,
                e.g. ``"900000"``. Set from
                ``HARNESS_CLAUDE_SDK_GATEWAY_AUTH_REFRESH_INTERVAL_MS``.
            bundle_dir: Materialized agent-bundle root, when the agent
                ships its own ``skills/`` directory. Used to expose
                bundled skills to Claude via ``--plugin-dir <bundle>``
                (the SDK's plugin convention loads SKILL.md files from
                ``<plugin>/skills/<dir>/``). ``None`` for agents
                without a bundled-skill directory — the harness skips
                the plugin-dir wiring.
            agent_name: Optional agent display name. When *bundle_dir*
                is set, used to write a one-line ``.claude-plugin/
                plugin.json`` manifest so bundled skills get clean
                ``<agent-name>:<skill-name>`` namespaced labels in
                Claude's skill listing (instead of being labeled by
                the bundle's tmp-dir basename).
            skills_filter: Host-skill filter (``"all"`` / ``"none"`` /
                ``list[str]``). Maps to the SDK's ``skills`` option:
                ``"all"`` → enable every host-discovered skill,
                ``"none"`` → empty list (no host skills exposed),
                list of names → only the named skills. Bundled
                skills loaded via ``bundle_dir`` are subject to the
                same listing filter (so ``"none"`` hides every skill
                from the model, bundled or host); agents that want
                bundled skills always visible while opting out of
                host skills should set this to a list naming their
                bundled skills explicitly. Defaults to ``"all"``.
            api_key_helper: Shell command the Claude CLI will invoke to
                retrieve a bearer token, e.g.
                ``"printf %s sk-ant-..."`` (set by the harness when
                ``executor.auth: {type: api_key, …}`` is declared).
                Injected into ``_extra_env`` as
                :data:`_CLAUDE_API_KEY_HELPER_ENV_KEY` so it reaches
                the SDK's ``settings.apiKeyHelper`` option at turn time.
        """
        # Fail loud: a Databricks model requires the gateway transport.
        if not gateway and model is not None and is_databricks_model_id(model):
            raise ValueError(
                f"Model {model!r} is a Databricks-hosted model but gateway "
                "routing is disabled (gateway=False). "
                "Set executor.profile in the agent spec, or configure a "
                f"Databricks provider with `{cli_invocation()} setup`, to route through "
                "the Databricks Anthropic gateway."
            )
        if system_prompt_preset not in (None, "claude_code"):
            raise ValueError("system_prompt_preset must be 'claude_code' or unset")
        self._system_prompt_preset = system_prompt_preset
        self._cwd = cwd
        self._os_env_spec = os_env
        self._os_env = os_env is not None
        self._model_override = model
        self._context_window = context_window
        self._permission_mode = permission_mode
        self._factory_role_automation = False
        self._gateway = gateway
        self._databricks_profile = databricks_profile
        self._gateway_host = gateway_host.rstrip("/") if gateway_host else None
        self._base_url_override = base_url_override
        self._gateway_auth_command = gateway_auth_command
        self._gateway_auth_refresh_interval_ms = _parse_optional_int(
            gateway_auth_refresh_interval_ms
        )
        self._bundle_dir = bundle_dir
        self._agent_name = agent_name
        self._skills_filter = skills_filter
        # Write the bundle's plugin manifest now (idempotent) so that
        # ``--plugin-dir <bundle>`` produces clean
        # ``<agent-name>:<skill-name>`` labels in Claude's skill
        # listing instead of the auto-derived tmpdir basename.
        if self._bundle_dir is not None and (self._bundle_dir / "skills").is_dir():
            try:
                ensure_bundle_plugin_manifest(self._bundle_dir, self._agent_name)
            except OSError as exc:
                logger.warning(
                    "could not write bundle plugin manifest at %s: %s",
                    self._bundle_dir,
                    exc,
                )
        self._tool_executor: ToolExecutor | None = None
        # Elicitation handler wired in by ExecutorAdapter. When set
        # (and permission_mode is not bypassPermissions), each tool
        # call is gated by an async approve/deny round-trip through
        # the Omnigent elicitation system rather than silently allowed.
        # ``None`` until the adapter installs it on first use.
        self._elicitation_handler: ElicitationHandler | None = None
        self._form_elicitation_handler: FormElicitationHandler | None = None
        # AskUserQuestion bridge installed by ExecutorAdapter; None until wired.
        self._ask_question_handler: AskQuestionHandler | None = None
        # Retry-status bridge installed by ExecutorAdapter; None until wired.
        self._tool_retry_notifier: ToolRetryNotifier | None = None
        # Live Claude SDK clients keyed by Omnigent session id.
        self._clients: dict[str, _ClaudeClientState] = {}
        self._pending_framework_context: dict[str, _FrameworkContextReceipt] = {}
        # Session keys whose Claude harness process crashed and must not be reused.
        self._crashed_sessions: dict[str, str] = {}
        # Force-close tasks for clients evicted on turn cancellation and
        # safety-check interrupts, kept referenced so they are not GC'd mid-run.
        self._cancel_close_tasks: set[asyncio.Task[None]] = set()
        # In-flight compactions of a restored history, keyed by session, so an
        # interrupt can stop one before the turn's client exists.
        self._replay_compactions: dict[str, asyncio.Task[_ReplayCompaction | None]] = {}
        self._interrupted_replays: set[str] = set()
        # Set by close(): a turn still starting must not launch summarizer CLIs.
        self._closed = False

        # True when the gateway transport was derived from a ~/.databrickscfg
        # profile (no gateway host or base URL supplied directly). Gates the
        # Databricks-specific default model in :meth:`run_turn`; the neutral
        # generic-provider gateway path leaves this False so it never selects
        # a ``databricks-*`` model.
        self._gateway_uses_databricks_profile = bool(
            gateway and self._gateway_host is None and base_url_override is None
        )
        self._resolved_default_model: str | None = None

        # Lazily-started local proxy that restores request fields the
        # Claude CLI strips on the gateway path (thinking.display).
        # Started on the first gateway turn — __init__ has no event loop.
        self._gateway_shim: ClaudeGatewayShim | None = None

        # Claude Code's model vocabulary for this gateway — alias pins and
        # canonical-to-served rewrites — read from the gateway's model listing
        # on the first gateway turn (see
        # :meth:`_apply_gateway_model_vocabulary`). ``None`` until resolved;
        # the resolved value may be empty (discovery found nothing).
        self._gateway_vocabulary: _GatewayModelVocabulary | None = None

        self._mcp_active_harnesses = active_harnesses

        # Eagerly resolve the gateway transport env so errors surface at
        # construction time.
        self._extra_env: dict[str, str] = {}
        if gateway:
            gateway_env = _resolve_gateway_env(
                databricks_profile,
                host_override=self._gateway_host,
                base_url_override=base_url_override,
                auth_command_override=self._gateway_auth_command,
                auth_refresh_interval_ms=self._gateway_auth_refresh_interval_ms,
            )
            if not gateway_env:
                raise OSError(
                    "ClaudeSDKExecutor(gateway=True) requires gateway credentials "
                    "from the gateway base URL / auth command or a valid "
                    "~/.databrickscfg profile."
                )
            self._extra_env.update(gateway_env)
        self._extra_env[_CLAUDE_CODE_ENABLE_TOOL_SEARCH_ENV] = "true"
        if entrypoint := os.environ.get("OMNIGENT_CLAUDE_CODE_ENTRYPOINT"):
            self._extra_env["CLAUDE_CODE_ENTRYPOINT"] = entrypoint

        # Pass the retry budget and response-header timeout to the Claude CLI.
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._extra_env.update(self._retry_policy.claude_cli.env())

        # api_key_helper: shell command the Claude CLI invokes to retrieve a
        # bearer token (``executor.auth: {type: api_key, …}`` path).  Must
        # be injected here (not read from os.environ) because
        # ``_get_or_create_client`` strips ``ANTHROPIC_API_KEY`` from
        # os.environ before connecting, and the executor reads
        # ``_CLAUDE_API_KEY_HELPER_ENV_KEY`` from ``_extra_env`` only.
        if api_key_helper:
            self._extra_env[_CLAUDE_API_KEY_HELPER_ENV_KEY] = api_key_helper
        self._model_auth_helper = self._extra_env.get(_CLAUDE_API_KEY_HELPER_ENV_KEY)

        effective_cwd = (
            _resolve_sandbox_cwd(self._os_env_spec.cwd, selected_cwd=self._cwd)
            if self._os_env_spec is not None
            else None
        )
        if self._os_env_spec is not None:
            validate_harness_sandbox(
                self._os_env_spec,
                "Claude SDK",
                cwd=effective_cwd,
                supports_egress_rules=True,
                supports_credential_proxy=True,
            )

        # Prefer system-installed claude over the SDK's bundled CLI.
        # The bundled CLI may be older and send beta flags that the
        # Databricks gateway doesn't support.
        self._prepared_cli: PreparedClaudeCli | None = None
        self._cli_wrapper_path: str | None = None
        self._cli_path: str | None = _find_system_claude()
        cli_source = "system"
        if self._cli_path is None and self._os_env_spec is not None:
            sandbox_spec = self._os_env_spec.sandbox or OSEnvSandboxSpec()
            if sandbox_spec.type != "none":
                self._cli_path = _find_bundled_claude()
                cli_source = "SDK-bundled"
                if self._cli_path is None:
                    raise OSError("Sandboxed Claude requires a system or SDK-bundled CLI")
        self._real_cli_path = self._cli_path
        self._cli_sandbox: SandboxPolicy | None = None
        self._cli_sandbox_cwd: str | None = None
        if self._cli_path:
            if self._os_env_spec is not None:
                user_settings_source_paths: tuple[pathlib.Path, ...] = ()
                user_settings_has_api_key_helper = False
                if not self._gateway and (
                    self._os_env_spec.sandbox is None or self._os_env_spec.sandbox.type != "none"
                ):
                    settings_env, user_settings_source_paths, user_settings_has_api_key_helper = (
                        _claude_user_settings_env_with_sources(str(effective_cwd))
                    )
                    self._extra_env = {
                        **settings_env,
                        **self._extra_env,
                    }
                prepared = prepare_claude_cli_path(
                    self._cli_path,
                    self._os_env_spec,
                    cwd=str(effective_cwd),
                    worker_env=self._extra_env,
                    bundle_dir=self._bundle_dir,
                    agent_name=self._agent_name,
                    databricks_profile=self._databricks_profile if self._gateway else None,
                    user_settings_source_paths=user_settings_source_paths,
                    user_settings_has_api_key_helper=user_settings_has_api_key_helper,
                    # The CLI owns its header deadline; allow the relay scheduling grace.
                    response_header_timeout_seconds=(
                        self._retry_policy.timeout_per_request_s + 30.0
                        if self._retry_policy.timeout_per_request_s is not None
                        else None
                    ),
                    request_body_transform=gateway_body_transform(
                        self._extra_env["ANTHROPIC_BASE_URL"]
                    )
                    if self._gateway
                    else None,
                )
                self._prepared_cli = prepared
                self._cli_sandbox = prepared.sandbox
                self._cli_sandbox_cwd = prepared.cwd
                if prepared.cwd is not None:
                    self._cwd = prepared.cwd
                elif self._cwd is None:
                    self._cwd = self._os_env_spec.cwd
                self._os_env = prepared.enable_native_tools
                if prepared.cli_path != self._cli_path:
                    self._cli_wrapper_path = prepared.cli_path
                    self._cli_path = prepared.cli_path
            else:
                prepared = prepare_tight_cli_process(self._cli_path, cwd=self._cwd)
                self._cli_sandbox = prepared.sandbox
                self._cli_sandbox_cwd = prepared.cwd
                if prepared.cwd is not None:
                    self._cwd = prepared.cwd
                if prepared.cli_path != self._cli_path:
                    self._cli_wrapper_path = prepared.cli_path
                    self._cli_path = prepared.cli_path
            logger.info("Using %s claude CLI: %s", cli_source, self._cli_path)
        else:
            logger.info("No system claude found; SDK will use bundled CLI")
        if self._os_env_spec is not None and self._cwd is None:
            self._cwd = self._os_env_spec.cwd

    def __del__(self) -> None:
        prepared = getattr(self, "_prepared_cli", None)
        if prepared is not None:
            with suppress(Exception):
                prepared.close()
        wrapper_path = getattr(self, "_cli_wrapper_path", None)
        if isinstance(wrapper_path, str):
            with suppress(Exception):
                pathlib.Path(wrapper_path).unlink(missing_ok=True)

    async def _route_options_through_gateway_shim(self, options: SdkOptions) -> None:
        """
        Point a new client's ``ANTHROPIC_BASE_URL`` at the local shim.

        On the gateway path the Claude CLI strips ``thinking.display``
        from its requests (experimental betas are disabled there),
        which silences opus thinking; the shim restores the field. See
        the :mod:`~omnigent.inner.claude_gateway_shim` module
        docstring for the full failure chain. No-op off the gateway
        path.

        :param options: SDK options about to be passed to
            ``ClaudeSDKClient``; ``options.env["ANTHROPIC_BASE_URL"]``
            is rewritten in place to the shim's loopback URL.
        :raises RuntimeError: If the gateway path produced options
            without an ``ANTHROPIC_BASE_URL`` — a config bug that
            would silently bypass the shim.
        """
        if not self._gateway:
            return
        if self._prepared_cli is not None and self._prepared_cli._egress_handle is not None:
            # The egress relay restores thinking on the authorized request.
            return
        env = getattr(options, "env", None)
        if not isinstance(env, dict) or "ANTHROPIC_BASE_URL" not in env:
            raise RuntimeError(
                "ClaudeSDKExecutor(gateway=True) built SDK options without "
                "env['ANTHROPIC_BASE_URL']; cannot route through the gateway shim."
            )
        if self._gateway_shim is None:
            self._gateway_shim = ClaudeGatewayShim(upstream_base_url=env["ANTHROPIC_BASE_URL"])
        await self._gateway_shim.start()
        env["ANTHROPIC_BASE_URL"] = self._gateway_shim.base_url

    async def _get_or_create_client(
        self,
        sdk: _ClaudeSDK,
        *,
        session_key: str,
        options: SdkOptions,
        model: str | None,
        static_api_key: str | None = None,
    ) -> _ClaudeClient:
        state = await self._get_or_create_client_state(
            sdk,
            session_key=session_key,
            options=options,
            model=model,
            static_api_key=static_api_key,
        )
        return state.client

    async def _get_or_create_client_state(
        self,
        sdk: _ClaudeSDK,
        *,
        session_key: str,
        options: SdkOptions,
        model: str | None,
        static_api_key: str | None = None,
    ) -> _ClaudeClientState:
        state = self._clients.get(session_key)
        if state is None:
            mcp_auth = _claude_mcp_auth_statuses()
            await self._route_options_through_gateway_shim(options)
            settings_file: pathlib.Path | None = None
            if self._prepared_cli is not None:
                options.settings = self._prepared_cli.settings_for_cli(
                    getattr(options, "settings", None)
                )
                handle = self._prepared_cli._egress_handle
                if handle is not None and handle.auth_token is not None:
                    assert options.settings is not None
                    settings_file = pathlib.Path(options.settings)
            # Tee CLI stderr so the connect timeout error carries the
            # tail; ``_on_stderr`` alone only logs at DEBUG.
            connect_stderr: list[str] = []
            original_stderr = getattr(options, "stderr", None)

            def _tee_stderr(line: str) -> None:
                connect_stderr.append(line)
                if original_stderr is not None:
                    original_stderr(line)

            options.stderr = _tee_stderr
            transcript = ClaudeCompactionTranscript()
            key_file = None
            try:
                if static_api_key is not None:
                    interpreter = sys.executable
                    if (
                        _windows_static_key_helper_command(interpreter, pathlib.Path("key"))
                        is None
                    ):
                        raise RuntimeError("Claude SDK helper interpreter is unavailable")
                    key_file = PrivateStaticKeyFile(static_api_key)
                    settings = json.loads(getattr(options, "settings", None) or "{}")
                    helper = _windows_static_key_helper_command(interpreter, key_file.path)
                    if helper is None:
                        raise RuntimeError("Claude SDK helper interpreter is unavailable")
                    settings["apiKeyHelper"] = helper
                    options.settings = json.dumps(settings, separators=(",", ":"))
                client = sdk.ClaudeSDKClient(
                    options,
                    transport=compaction_transport(
                        options, transcript, elicitation_handler=self._handle_mcp_elicitation
                    ),
                )
            except BaseException:
                options.stderr = original_stderr
                try:
                    if key_file is not None:
                        key_file.close()
                finally:
                    _release_client_cli(None, None, settings_file)
                raise
            connected = False
            try:
                # CLAUDECODE must be absent (not just empty) in the child
                # env — otherwise the claude cli reports a nested-session
                # error. The SDK merges ``os.environ`` with ``options.env``,
                # so we unset in ``os.environ`` for the spawn window.
                #
                # ANTHROPIC_API_KEY is also stripped so the CLI uses its
                # subscription auth rather than a developer API key that
                # would charge separately. Safe even in Databricks mode:
                # ``options.settings`` explicitly sets apiKeyHelper and
                # ``options.env`` sets the Databricks base URL, so the
                # Claude CLI does not need an inherited Anthropic key.
                #
                # DATABRICKS-PATCH(claude-sdk-gateway-betas): on the Databricks
                # gateway we negotiate betas rather than disabling them, but
                # *omitting* CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS from
                # ``options.env`` does not beat an INHERITED one — a parent launcher
                # may export it (the arca/isaac runners do), and the merge puts os.environ
                # under options.env. Without this the child still strips
                # interleaved-thinking and the gateway still answers 400. Scoped
                # to launches that negotiate (CLAUDE_CODE_USE_GATEWAY): the
                # non-gateway branch re-adds the key through ``options.env``,
                # which wins over os.environ, and a non-gateway session keeps
                # whatever it inherited.
                sdk_env = getattr(options, "env", None)
                with ExitStack() as env_stack:
                    env_stack.enter_context(_unset_env_var("CLAUDECODE"))
                    env_stack.enter_context(_unset_env_var("ANTHROPIC_API_KEY"))
                    if static_api_key is not None:
                        # Harness transport commands can contain the literal static key.
                        for name in (
                            "HARNESS_CLAUDE_SDK_API_KEY_HELPER",
                            "HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND",
                        ):
                            env_stack.enter_context(_unset_env_var(name))
                    if isinstance(sdk_env, dict) and "CLAUDE_CODE_USE_GATEWAY" in sdk_env:
                        env_stack.enter_context(
                            _unset_env_var("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS")
                        )
                    await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT_SECONDS)
                runtime_connection = ExecutorRuntimeConnection(
                    id=uuid.uuid4().hex, harness="claude-sdk", session_key=session_key
                )
                connected = True
            except TimeoutError as exc:
                tail = "\n".join(line.rstrip() for line in connect_stderr[-40:])
                detail = tail or "(no CLI stderr captured)"
                logger.warning(
                    "Claude SDK connect timed out after %ds; CLI stderr tail:\n%s",
                    int(_CONNECT_TIMEOUT_SECONDS),
                    detail,
                )
                raise TimeoutError(
                    f"Claude SDK client connect timed out after "
                    f"{int(_CONNECT_TIMEOUT_SECONDS)}s. CLI stderr tail:\n{detail}"
                ) from exc
            except Exception as exc:
                # The CLI may exit immediately (e.g. ``unknown option``) before
                # the SDK's async stderr reader has flushed all output.  A brief
                # yield lets pending reader callbacks deliver remaining lines so
                # the error message is useful rather than just "Command failed
                # with exit code 1; Check stderr output for details".
                await asyncio.sleep(0.1)
                tail = "\n".join(line.rstrip() for line in connect_stderr[-40:])
                detail = tail or "(no CLI stderr captured)"
                logger.error(
                    "Claude SDK connect failed: %s\nCLI stderr tail:\n%s",
                    exc,
                    detail,
                )
                raise RuntimeError(
                    f"Claude SDK connect failed: {exc}\nCLI stderr:\n{detail}"
                ) from exc
            finally:
                # Restore on both paths so post-connect stderr flows
                # directly to the original callback and ``connect_stderr``
                # can be GC'd instead of growing for the session lifetime.
                options.stderr = original_stderr
                if not connected:
                    try:
                        await self._force_close_client(client)
                    finally:
                        try:
                            if key_file is not None:
                                key_file.close()
                        finally:
                            _release_client_cli(None, None, settings_file)
            current_task: asyncio.Task[None] | None = cast(
                "asyncio.Task[None] | None", asyncio.current_task()
            )
            state = _ClaudeClientState(
                client=client,
                model=model,
                runtime_connection=runtime_connection,
                static_key_file=key_file,
                settings_file=settings_file,
                loop=asyncio.get_running_loop(),
                task=current_task,
                effort=getattr(options, "effort", None),
                transcript=transcript,
                mcp_auth=mcp_auth,
            )
            self._clients[session_key] = state
            self._crashed_sessions.pop(session_key, None)
            return state

        if state.model != model:
            await state.client.set_model(model)
            state.model = model
        return state

    def _server_reviews_automation(self, name: str) -> bool:
        """Delegate role automation consent to the MCP gate's live Factory check."""
        return (
            self._factory_role_automation
            and getattr(self, "_policy_evaluator", None) is not None
            and name in ("sys_scheduled_task_create", "sys_scheduled_task_update")
        )

    def _consented_relay_executor(
        self, tool_executor: ToolExecutor, consents: _RelayConsents
    ) -> ToolExecutor:
        """The executor a managed relay dispatches through, asking consent as the CLI would.

        Outside pre-approving modes, calls require CLI consent. Role automations
        delegate to mandatory server policy, which checks live Factory activation.
        """
        from claude_agent_sdk import PermissionResultAllow

        async def dispatch(name: str, arguments: ToolArgs) -> ToolResult:
            if (
                self._permission_mode not in CLAUDE_PREAPPROVED_MODES
                and not self._server_reviews_automation(name)
                and not consents.consume(name, arguments)
            ):
                verdict = await self._can_use_tool_gate(
                    f"{_OMNIGENT_MCP_PREFIX}{name}", arguments, None
                )
                if not isinstance(verdict, PermissionResultAllow):
                    return {"error": f"Omnigent tool {name!r} was not approved", "blocked": True}
            return await tool_executor(name, arguments)

        return dispatch

    def _build_managed_cli_launcher(
        self, options: SdkOptions, relay: _ManagedMcpRelay | None
    ) -> str:
        assert self._cli_sandbox is not None and self._real_cli_path is not None
        access = self._prepared_cli.model_access if self._prepared_cli is not None else None
        managed_dirs = _claude_managed_config_dirs()
        if access is not None:
            _validate_claude_managed_config(managed_dirs, access.source_env_names)
        policy = _client_cli_sandbox(
            self._cli_sandbox,
            managed_config_dirs=managed_dirs,
            bridge_dir=relay.bridge_dir if relay is not None else None,
            socket_dir=relay.socket_dir if relay is not None else None,
        )
        overrides = None
        if access is not None:
            policy = access.protect_sources(policy, pathlib.Path(self._cwd or os.getcwd()))
            overrides = options.env
            policy = with_spawn_env_allowlist(
                policy, [*(policy.spawn_env_allowlist or []), *overrides]
            )
        return create_exec_launcher(
            self._real_cli_path,
            policy,
            cwd=self._cwd,
            env_overrides=overrides,
        )

    async def _prepare_managed_cli(
        self, options: SdkOptions, relay_tools: list[ToolSpec] | None, session_key: str
    ) -> tuple[_ManagedMcpRelay | None, str | None]:
        """Point a new CLI's managed relay entry at its own relay, or at nothing.

        The SDK merges this process's environment into the CLI's, so relay variables
        inherited from an enclosing session are blanked rather than left out. Under a
        sandbox the CLI also gets its own launcher, which exposes the managed config
        and only this client's bridge.

        :returns: The started relay and launcher, each ``None`` when not needed.
        """
        from omnigent.harnesses.claude_native.bridge import MANAGED_MCP_RELAY_ENV_NAMES

        relay = None
        tool_executor = self._query_tool_executor(session_key, [options])
        if relay_tools is not None and tool_executor is not None:
            consents = _RelayConsents()
            relay = _ManagedMcpRelay(
                relay_tools,
                self._consented_relay_executor(tool_executor, consents),
                asyncio.get_running_loop(),
            )
            options.env.update(relay.env)
            gate = getattr(options, "can_use_tool", None)
            if gate is not None:
                options.can_use_tool = _recording_consents(gate, consents)
        else:
            # Empty values make the entry's command fail instead of reaching a bridge.
            options.env.update(dict.fromkeys(MANAGED_MCP_RELAY_ENV_NAMES, ""))
        if self._cli_sandbox is None or self._real_cli_path is None:
            return relay, None
        build_task = asyncio.create_task(
            asyncio.to_thread(self._build_managed_cli_launcher, options, relay)
        )
        try:
            with harness_sandbox_preparation():
                launcher = await asyncio.shield(build_task)
        except BaseException:
            try:
                await await_cleanup_task(build_task)
            except BaseException:  # noqa: BLE001 - cleanup must finish after cancellation
                launcher = None
            else:
                launcher = build_task.result()
            cleanup_task = asyncio.create_task(
                asyncio.to_thread(_release_client_cli, relay, launcher)
            )
            await await_cleanup_task(cleanup_task)
            raise
        options.cli_path = launcher
        return relay, launcher

    async def _open_client(
        self,
        sdk: _ClaudeSDK,
        *,
        session_key: str,
        options: SdkOptions,
        model: str | None,
        static_api_key: str | None,
        prepare_cli: bool,
        relay_tools: list[ToolSpec] | None,
    ) -> _ClaudeClientState:
        """
        Return the session's client, launching a new CLI with its managed resources.

        :param prepare_cli: Whether a new CLI needs a managed relay entry or launcher.
        :param relay_tools: Tools the managed relay serves, or ``None`` for none.
        :returns: The connected client's state.
        """
        mcp_relay = None
        cli_launcher = None
        # Freeze the full turn environment before a new contained CLI starts.
        if prepare_cli and session_key not in self._clients:
            mcp_relay, cli_launcher = await self._prepare_managed_cli(
                options, relay_tools, session_key
            )
        try:
            state = await self._get_or_create_client_state(
                sdk,
                session_key=session_key,
                options=options,
                model=model,
                **({"static_api_key": static_api_key} if static_api_key is not None else {}),
            )
        except BaseException:
            await asyncio.to_thread(_release_client_cli, mcp_relay, cli_launcher)
            raise
        if mcp_relay is not None or cli_launcher is not None:
            state.mcp_relay, state.cli_launcher = mcp_relay, cli_launcher
        return state

    async def _compact_replayed_history(
        self,
        sdk: _ClaudeSDK,
        *,
        messages: list[Message],
        budget: int,
        compact_all: bool,
        session_key: str,
        options: SdkOptions,
        model: str | None,
        static_api_key: str | None,
        managed_mcp: bool,
        prepare_cli: bool,
        billing: _SummaryBilling,
    ) -> _ReplayCompaction | None:
        """
        Summarize the restored history a fresh client's replay cannot fit.

        A summary that still leaves the replay over budget is summarized again
        with the oldest retained messages.

        :param messages: Conversation history ending at the turn's user message.
        :param budget: Estimated replay tokens allowed, e.g. ``100000``.
        :param compact_all: Summarize every message before the latest user
            message, for a ``/compact`` command, which is itself dropped.
        :param managed_mcp: Whether an enterprise MCP config is present.
        :param billing: Collects every summarizer call's usage, failed ones included.
        :returns: The compacted history, or ``None`` when summarizing failed, a
            policy rejected a summary request or response, or
            the result still does not fit, so the caller trims as before.
        """
        summary_limit = _REPLAY_SUMMARY_MAX_TOKENS
        env = getattr(options, "env", None) or {}
        configured_output = str(env.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS", ""))
        if configured_output.isdigit():
            # The summarizer inherits the turn's output cap; a longer summary would be cut.
            summary_limit = min(summary_limit, int(configured_output) // 2)
        summary_tokens = max(min(int(budget * _REPLAY_SUMMARY_BUDGET_SHARE), summary_limit), 1)
        chunk_tokens = max(budget - summary_tokens, 1)
        try:
            async with asyncio.timeout(_REPLAY_COMPACTION_TIMEOUT_SECONDS):
                return await self._summarize_until_replay_fits(
                    sdk,
                    messages=messages,
                    budget=budget,
                    summary_tokens=summary_tokens,
                    chunk_tokens=chunk_tokens,
                    compact_all=compact_all,
                    session_key=session_key,
                    options=options,
                    model=model,
                    static_api_key=static_api_key,
                    managed_mcp=managed_mcp,
                    prepare_cli=prepare_cli,
                    billing=billing,
                )
        except Exception:  # any summarizer failure falls back to trimming
            logger.warning(
                "ClaudeSDKExecutor: could not summarize restored history for session %s; "
                "replaying only the newest messages that fit.",
                session_key,
                exc_info=True,
            )
            return None

    async def _summarize_until_replay_fits(
        self,
        sdk: _ClaudeSDK,
        *,
        messages: list[Message],
        budget: int,
        summary_tokens: int,
        chunk_tokens: int,
        compact_all: bool,
        session_key: str,
        options: SdkOptions,
        model: str | None,
        static_api_key: str | None,
        managed_mcp: bool,
        prepare_cli: bool,
        billing: _SummaryBilling,
    ) -> _ReplayCompaction | None:
        """
        Summarize in rounds until the summary and retained history fit *budget*.

        :returns: The compacted history, or ``None`` when it still does not fit.
        :raises Exception: Whatever a summarizer call raised.
        """
        if compact_all:
            latest_index = max(i for i, msg in enumerate(messages) if msg.get("role") == "user")
            omitted, retained = messages[:latest_index] + messages[latest_index + 1 :], []
        else:
            omitted, retained = _split_replayed_history(messages, chunk_tokens)
            # Later rounds retain only some of these; spend no summary on a lossy checkpoint.
            if not _checkpoint_survives_storage(retained):
                logger.warning(
                    "ClaudeSDKExecutor: restored history for session %s retains attachments "
                    "a checkpoint cannot keep; replaying only the newest messages that fit.",
                    session_key,
                )
                return None
        calls = 0
        for _ in range(_REPLAY_COMPACTION_MAX_ROUNDS):
            summary = ""
            transcripts = _replay_summary_chunks(omitted, chunk_tokens)
            calls += len(transcripts)
            if calls > _REPLAY_SUMMARY_MAX_CALLS:
                raise RuntimeError(
                    f"restored history needs more than {_REPLAY_SUMMARY_MAX_CALLS} "
                    "summarizer calls"
                )
            for transcript in transcripts:
                summary = await self._run_replay_summary(
                    sdk,
                    _replay_summary_request(transcript, summary, summary_tokens),
                    session_key=session_key,
                    options=_replay_summary_options(
                        sdk, options, strict_mcp_config=not managed_mcp
                    ),
                    model=model,
                    static_api_key=static_api_key,
                    prepare_cli=prepare_cli,
                    billing=billing,
                )
            summary_message = _replay_summary_message(summary)
            compacted = [summary_message, *retained]
            if compact_all:
                # A lone message is never split out of a replay, so measure it, leaving
                # the summary allowance for the conversation that follows.
                fits = (
                    _estimated_replay_tokens(_render_prior_message(summary_message))
                    <= chunk_tokens
                )
            else:
                fits = not _split_replayed_history(compacted, budget)[0]
            if fits:
                logger.info(
                    "ClaudeSDKExecutor: summarized %d restored messages for session %s",
                    len(omitted),
                    session_key,
                )
                return _ReplayCompaction(summary=summary, messages=compacted)
            if compact_all:
                omitted = [summary_message]
            else:
                omitted, retained = _split_replayed_history(compacted, chunk_tokens)
        logger.warning(
            "ClaudeSDKExecutor: restored history for session %s still exceeds %d tokens "
            "after summarizing; replaying only the newest messages that fit.",
            session_key,
            budget,
        )
        return None

    async def _run_replay_summary(
        self,
        sdk: _ClaudeSDK,
        request: str | list[_JsonObject],
        *,
        session_key: str,
        options: SdkOptions,
        model: str | None,
        static_api_key: str | None,
        prepare_cli: bool,
        billing: _SummaryBilling,
    ) -> str:
        """
        Run one summarizer request on its own short-lived CLI.

        The turn's LLM policies apply to each request and response, as to any
        round trip; a request they do not allow is never sent.

        :param request: Prompt from :func:`_replay_summary_request`.
        :param session_key: The session whose history is summarized.
        :param options: Options from :func:`_replay_summary_options`.
        :param billing: Receives the call's usage, even when the summary is rejected
            or the call fails before its result.
        :returns: The summary text.
        :raises RuntimeError: If a policy rejects the request or response, or the
            CLI reports an error, truncates the reply, ends without a result or
            returns no text.
        """
        if self._closed:
            raise RuntimeError("Claude SDK executor closed before summarizing")
        await self._check_replay_summary_policy(
            "PHASE_LLM_REQUEST",
            {
                **_llm_request_policy_data(
                    model=model,
                    prompt=request,
                    tools_count=0,
                    system_prompt=getattr(options, "system_prompt", None),
                ),
                "replay_summary": True,
            },
        )
        key = f"{session_key}{_REPLAY_SUMMARY_KEY_SUFFIX}"
        texts: list[str] = []
        result_text: str | None = None
        call_usage = _SummaryBilling()
        # Per assistant message id: the CLI repeats a message's usage on each content block.
        observed_usage: dict[object, object] = {}
        # Unset when no model is pinned; the CLI reports the one it chose.
        call_model = model
        try:
            client_state = await self._open_client(
                sdk,
                session_key=key,
                options=options,
                model=model,
                static_api_key=static_api_key,
                prepare_cli=prepare_cli,
                relay_tools=None,
            )
            client = client_state.client
            await client.query(
                request
                if isinstance(request, str)
                else _multimodal_message_iter(request, session_id=key),
                session_id=key,
            )
            async for message in client.receive_response():
                if isinstance(message, sdk.AssistantMessage):
                    call_model = (
                        concrete_reported_model(getattr(message, "model", None)) or call_model
                    )
                    usage = getattr(message, "usage", None)
                    if usage is not None:
                        message_id = getattr(message, "message_id", None)
                        observed_usage[message_id or len(observed_usage)] = usage
                    error = getattr(message, "error", None)
                    if error or getattr(message, "stop_reason", None) == "max_tokens":
                        raise RuntimeError(f"Claude summarizer failed: {error or 'max_tokens'}")
                    texts.extend(
                        block.text for block in message.content if isinstance(block, sdk.TextBlock)
                    )
                elif isinstance(message, sdk.ResultMessage):
                    # The result's usage covers the call; spent tokens count even when
                    # the summary is then rejected.
                    observed_usage = {"result": message.usage}
                    stop_reason = getattr(message, "stop_reason", None)
                    if message.is_error or stop_reason == "max_tokens":
                        raise RuntimeError(
                            "Claude summarizer failed: "
                            f"{message.result or stop_reason or message.subtype}"
                        )
                    result_text = message.result or ""
        except asyncio.CancelledError:
            self._evict_client_on_cancel(key)
            raise
        finally:
            for usage in observed_usage.values():
                billing.add(usage, call_model)
                call_usage.add(usage, call_model)
            if call_usage.usage:
                _notify_usage_from_dict(model=call_model, usage=call_usage.merged_into(None))
            await self._close_live_client(key)
        if result_text is None:
            raise RuntimeError("Claude summarizer ended without a result")
        summary = (result_text or "".join(texts)).strip()
        if not summary:
            raise RuntimeError("Claude summarizer returned no text")
        await self._check_replay_summary_policy(
            "PHASE_LLM_RESPONSE",
            {
                "model": call_model,
                "text_preview": summary[:500],
                "tool_calls_count": 0,
                "usage": call_usage.merged_into(None) or {},
                "replay_summary": True,
            },
        )
        return summary

    async def _check_replay_summary_policy(self, phase: str, data: _JsonObject) -> None:
        """
        Apply the turn's LLM policy to one summarizer round trip.

        The server resolves an approval verdict into allow or deny before
        answering; any verdict still not allowing the call rejects the summary,
        and the turn trims instead. Policies see the first 500 characters of a
        request, as for the turn's own request; the summarized messages already
        passed policy when they were first sent.

        :param phase: ``"PHASE_LLM_REQUEST"`` or ``"PHASE_LLM_RESPONSE"``.
        :param data: The phase's payload.
        :raises RuntimeError: If the verdict is anything but allow.
        """
        policy_eval = getattr(self, "_policy_evaluator", None)
        if policy_eval is None:
            return
        verdict = await policy_eval(phase, data)
        if verdict.action not in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"):
            raise RuntimeError(
                f"Summary {phase} not allowed by policy ({verdict.action}): "
                f"{verdict.reason or 'no reason given'}"
            )

    async def _reconnect_signed_in_mcp_servers(self, state: _ClaudeClientState) -> bool:
        """Reconnect servers the host reports signed in since this client last checked.

        The CLI connects MCP servers only at startup, so one that failed while its
        sign-in was pending stays failed for the life of the client.

        :returns: ``False`` when the CLI is still busy with a timed-out request and
            would hold the next prompt, so the client must be replaced.
        """
        current = _claude_mcp_auth_statuses()
        signed_in = {
            name
            for name, status in current.items()
            if status == "connected" and state.mcp_auth.get(name) != "connected"
        }
        try:
            # Wait out a panel request in flight: if it times out, that CLI holds the prompt.
            async with state.mcp_control_lock:
                if state.mcp_control_timed_out:
                    return False
                retry = (
                    await _reconnect_failed_mcp_servers(state.client, signed_in)
                    if signed_in
                    else set()
                )
        except TimeoutError:
            logger.warning(
                "Reconnecting MCP servers timed out; restarting the Claude CLI, "
                "which connects them as it starts"
            )
            return False
        # A server left out of the snapshot is checked again next turn.
        state.mcp_auth = {name: status for name, status in current.items() if name not in retry}
        return True

    async def close_session(
        self, session_key: str, *, expected_client: _ClaudeClient | None = None
    ) -> None:
        current = self._clients.get(session_key)
        if expected_client is None or (current is not None and current.client is expected_client):
            self._crashed_sessions.pop(session_key, None)
        await self._close_live_client(session_key, expected_client=expected_client)

    def _detach_client_state(
        self, session_key: str, expected_client: _ClaudeClient | None
    ) -> _ClaudeClientState | None:
        """Detach only the captured client when retiring a particular turn."""
        state = self._clients.get(session_key)
        if state is None or (expected_client is not None and state.client is not expected_client):
            return None
        return self._clients.pop(session_key)

    def _has_replacement_client(self, session_key: str, client: _ClaudeClient) -> bool:
        state = self._clients.get(session_key)
        return state is not None and state.client is not client

    async def _close_live_client(
        self, session_key: str, *, expected_client: _ClaudeClient | None = None
    ) -> None:
        state = self._detach_client_state(session_key, expected_client)
        if state is None:
            return
        try:
            await self._disconnect_client_state(session_key, state)
        finally:
            await _close_managed_mcp_relay(state)

    async def _disconnect_client_state(self, session_key: str, state: _ClaudeClientState) -> None:
        try:
            current_loop = asyncio.get_running_loop()
            current_task = asyncio.current_task()
        except RuntimeError:
            current_loop = None
            current_task = None

        same_loop = state.loop is None or current_loop is state.loop
        same_task = state.task is None or current_task is state.task
        if not (same_loop and same_task):
            logger.debug(
                "Force-closing Claude SDK client for session %s (different event loop/task; "
                "expected once the connecting turn has finished, e.g. idle reap / shutdown)",
                session_key,
            )
            await self._force_close_client(state.client)
            return
        try:
            await state.client.disconnect()
        except RuntimeError as exc:
            if "different task" not in str(exc):
                raise
            logger.debug(
                "Force-closing Claude SDK client for session %s (different task; "
                "expected once the connecting turn has finished, e.g. idle reap / shutdown)",
                session_key,
            )
        finally:
            # The SDK's disconnect() leaves its transport open, including on failure.
            await self._force_close_client(state.client)

    def _provider_auth_hint(self) -> str:
        """Say where to fix a credential Claude Code could not authenticate with.

        A Databricks profile gets the exact re-login command; other modes use
        :func:`_claude_auth_remediation`.

        :returns: One sentence, e.g. ``"Check your selected ~/.databrickscfg
            profile; re-authenticate with `databricks auth login --profile oss`."``
        """
        if self._gateway_uses_databricks_profile:
            if self._databricks_profile:
                login = f"databricks auth login --profile {shlex.quote(self._databricks_profile)}"
            else:
                # No named profile: the token is minted with ``--host``, and this
                # path's base URL is always ``<workspace host>/ai-gateway/anthropic``.
                base_url = urlsplit(self._extra_env.get("ANTHROPIC_BASE_URL", ""))
                login = f"databricks auth login --host {base_url.scheme}://{base_url.netloc}"
            return f"Check your selected ~/.databrickscfg profile; re-authenticate with `{login}`."
        return _claude_auth_remediation(databricks_profile=False, gateway=bool(self._gateway))

    def _evict_client_on_cancel(
        self, session_key: str, *, expected_client: _ClaudeClient | None = None
    ) -> None:
        state = self._detach_client_state(session_key, expected_client)
        if state is None:
            return
        # Close in the background: an await here runs under an in-flight
        # cancellation and could itself be cancelled, leaking the CLI process.
        task = asyncio.create_task(self._force_close_evicted_client(state))
        self._cancel_close_tasks.add(task)
        task.add_done_callback(self._cancel_close_tasks.discard)

    async def _force_close_evicted_client(self, state: _ClaudeClientState) -> None:
        try:
            await self._force_close_client(state.client)
        finally:
            await _close_managed_mcp_relay(state)

    async def _evict_terminated_client(self, session_key: str) -> None:
        """Discard a cached client after its CLI child exits."""
        state = self._clients.get(session_key)
        if state is None:
            return
        transport = getattr(state.client, "_transport", None)
        process = getattr(transport, "_process", None)
        # A non-None returncode is exactly the reaped-corpse state the SDK's
        # write() refuses; a missing transport/process reads as alive and is skipped.
        returncode = getattr(process, "returncode", None)
        if returncode is None:
            return
        logger.warning(
            "Claude SDK CLI for session %s terminated between turns "
            "(exit code: %s); discarding the dead client so this turn "
            "rebuilds a fresh one.",
            session_key,
            returncode,
        )
        await self._close_live_client(session_key, expected_client=state.client)

    async def close(self) -> None:
        self._closed = True
        # A turn whose summary is stopped here ends cancelled instead of starting its turn.
        for session_key, compaction in self._replay_compactions.items():
            self._interrupted_replays.add(session_key)
            compaction.cancel()

        async def release_owned_resources() -> None:
            first_error: BaseException | None = None
            for session_key in list(self._clients):
                try:
                    await self.close_session(session_key)
                except BaseException as exc:  # noqa: BLE001 - finish releasing other clients
                    if first_error is None:
                        first_error = exc
            shim, self._gateway_shim = self._gateway_shim, None
            if shim is not None:
                try:
                    await shim.aclose()
                except BaseException as exc:  # noqa: BLE001 - relay cleanup still follows
                    if first_error is None:
                        first_error = exc
            prepared, self._prepared_cli = self._prepared_cli, None
            if prepared is not None:
                try:
                    await run_sync_on_thread(prepared.close)
                except BaseException as exc:  # noqa: BLE001 - preserve the first failure
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error

        cleanup_task = asyncio.create_task(release_owned_resources())
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            try:
                await await_cleanup_task(cleanup_task)
            except BaseException:  # noqa: BLE001 - preserve the original cancellation
                logger.warning("Claude SDK cleanup failed after cancellation")
            raise

    async def interrupt_session(self, session_key: str) -> bool:
        compaction = self._replay_compactions.get(session_key)
        if compaction is not None:
            self._interrupted_replays.add(session_key)
            compaction.cancel()
            return True
        state = self._clients.get(session_key)
        if state is None:
            return False
        state.interruption_marker_pending = True
        if state.interrupted:
            return True
        state.interrupted = True
        state.interrupt_requested.set()
        try:
            await asyncio.wait_for(state.client.interrupt(), timeout=_INTERRUPT_TIMEOUT_SECONDS)
            return True
        except asyncio.CancelledError:
            state.interrupted = False
            if state.safety_check_failure is None:
                state.interrupt_requested.clear()
            raise
        except Exception as exc:  # noqa: BLE001 — interrupt is best-effort
            logger.warning(
                "Claude SDK interrupt failed for session %s: %s",
                session_key,
                exc,
            )
        # The turn may still be running, so drop the session; the next turn
        # replays history, including the interruption marker, in a fresh one.
        try:
            await self.close_session(session_key, expected_client=state.client)
            return True
        except Exception as exc:  # noqa: BLE001 — close failures surface via False return
            logger.warning(
                "Claude SDK session close after interrupt failed for session %s: %s",
                session_key,
                exc,
            )
            return False

    async def enqueue_session_message(
        self,
        session_key: str,  # noqa: ARG002
        content: str | Message,  # noqa: ARG002
    ) -> bool:
        # query() queues a NEW turn on the SDK's stdin; it does not inject
        # into the turn already running. Returning False lets the adapter's
        # buffer hold the message and re-deliver it as a continuation turn
        # once the active turn ends, preserving in-order delivery.
        return False

    @staticmethod
    async def _force_close_client(client: _ClaudeClient) -> None:
        # getattr defensively: runs on the success path too, so must
        # no-op against test fakes that only stub `disconnect`.
        query = getattr(client, "_query", None)
        if query is not None:
            query._closed = True
            tg = getattr(query, "_tg", None)
            if tg is not None:
                with suppress(Exception):
                    tg.cancel_scope.cancel()

        transport = getattr(client, "_transport", None)
        if transport is not None:
            cancel_elicitations = getattr(transport, "cancel_pending_elicitations", None)
            if cancel_elicitations is not None:
                await cancel_elicitations()
            # The SDK's stderr reader changed shape across revs: current
            # claude-agent-sdk (>=0.2.x) exposes a single ``_stderr_task``
            # TaskHandle with ``cancel()``; older revs an anyio
            # ``_stderr_task_group``. Probe both via getattr so a force-close
            # never raises AttributeError out of lifespan shutdown (which
            # crashed the runner on session stop).
            stderr_task = getattr(transport, "_stderr_task", None)
            if stderr_task is not None:
                with suppress(Exception):
                    stderr_task.cancel()
            else:
                stderr_tg = getattr(transport, "_stderr_task_group", None)
                if stderr_tg is not None:
                    with suppress(Exception):
                        stderr_tg.cancel_scope.cancel()

            for stream in (
                transport._stdout_stream,
                transport._stdin_stream,
                transport._stderr_stream,
            ):
                if stream is not None:
                    _best_effort_close(stream)

            process = transport._process
            if process is not None:
                if process.returncode is None:
                    _terminate_process_tree(process)
                    try:
                        with suppress(Exception):
                            await asyncio.wait_for(process.wait(), timeout=5)
                    except TimeoutError:
                        _kill_process_tree(process)
                        with suppress(Exception):
                            await process.wait()
                    except asyncio.CancelledError:
                        _kill_process_tree(process)
                        with suppress(Exception):
                            await process.wait()

                _best_effort_close(process)
                # The SDK's `transport._process` is an anyio Process;
                # `_best_effort_close` can't reach its asyncio
                # transport (no sync `close`). Close it explicitly.
                close_anyio_subprocess_transport(process)

            transport._process = None
            transport._stdout_stream = None
            transport._stdin_stream = None
            transport._stderr_stream = None
            if getattr(transport, "_stderr_task", None) is not None:
                transport._stderr_task = None
            if getattr(transport, "_stderr_task_group", None) is not None:
                transport._stderr_task_group = None
            transport._ready = False

        client._query = None
        client._transport = None

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        return True

    def replays_tool_history(self) -> bool:
        return True

    def supports_live_message_queue(self) -> bool:
        # The SDK has no API to inject into an active turn; claiming this
        # capability caused the one-turn-behind desync described in #3472.
        return False

    def supports_live_mcp_control(self) -> bool:
        return True

    async def _mcp_control[T](
        self, state: _ClaudeClientState, request: Callable[[], Awaitable[T]], timeout: float
    ) -> T:
        """Send one MCP control request, marking the client for replacement if it times out.

        Waiting for another control request to finish counts toward *timeout*
        but leaves the client in place: that CLI is busy, not stuck.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        async with asyncio.timeout_at(deadline):
            await state.mcp_control_lock.acquire()
        try:
            # A CLI still busy with a timed-out request would hold this one too.
            if state.mcp_control_timed_out:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                return await request()
        except TimeoutError:
            state.mcp_control_timed_out = True
            raise
        finally:
            state.mcp_control_lock.release()

    async def live_mcp_statuses(self, session_key: str) -> list[LiveMcpServerStatus] | None:
        state = self._clients.get(session_key)
        if state is None:
            return None
        response = await self._mcp_control(
            state, state.client.get_mcp_status, _MCP_STATUS_TIMEOUT_SECONDS
        )
        return _live_mcp_statuses(response)

    async def reconnect_live_mcp_server(self, session_key: str, name: str) -> None:
        state = self._clients.get(session_key)
        if state is None:
            raise LiveMcpHarnessNotRunning(session_key)

        # Check and reconnect in one lock hold, so both reach the same CLI.
        async def check_and_reconnect() -> None:
            if self._clients.get(session_key) is not state:
                raise LiveMcpHarnessNotRunning(session_key)
            response = await state.client.get_mcp_status()
            if name not in {status.name for status in _live_mcp_statuses(response)}:
                raise LiveMcpServerUnknown(name)
            try:
                await state.client.reconnect_mcp_server(name)
            except Exception as exc:
                # The SDK raises a bare Exception carrying the CLI's own error reply.
                if type(exc) is Exception and exc.__cause__ is None:
                    raise LiveMcpReconnectRefused(str(exc)) from exc
                raise

        await self._mcp_control(
            state,
            check_and_reconnect,
            _MCP_STATUS_TIMEOUT_SECONDS + _MCP_RECONNECT_TIMEOUT_SECONDS,
        )

    def supports_tool_boundary_interrupt(self) -> bool:
        return True

    def resumes_after_interrupt(self) -> bool:
        return True

    def max_context_tokens(self) -> int | None:
        return None  # SDK manages its own context

    def _session_key(self, messages: list[Message]) -> str:
        for msg in reversed(messages):
            session_id = msg.get("session_id")
            if session_id:
                return str(session_id)
            metadata = msg.get("metadata", {})
            if isinstance(metadata, dict) and metadata.get("session_id"):
                return str(metadata["session_id"])
        return "default"

    async def _apply_gateway_model_vocabulary(
        self,
        env: dict[str, str],
        auth_command: str | None,
        *,
        static_api_key: str | None = None,
    ) -> dict[str, str]:
        """
        Pin the family aliases in *env* and report Claude Code's id rewrites.

        On a gateway transport, list the gateway's models once and derive both
        halves of Claude Code's model vocabulary from that listing: the
        ``ANTHROPIC_DEFAULT_*_MODEL`` pins that resolve a family alias to a
        served id, and the canonical-to-served rewrites for the ids the CLI
        names on its own (its refusal-fallback route table). A no-op off the
        gateway, where a direct Anthropic endpoint speaks canonical ids itself.

        Pins already present are respected. The rewrites still apply to those
        launches: pinning an alias does not teach Claude Code how this gateway
        spells the canonical ids its own route table names.

        :param env: The child-process env dict, mutated in place with the pins.
        :param auth_command: The gateway ``apiKeyHelper`` command used to mint
            a bearer for the model listing.
        :param static_api_key: Literal key when Windows rewrites a static
            helper; gateway listing then does not execute the child-only helper.
        :returns: Canonical-to-served rewrites for the ``modelOverrides``
            setting. Empty off the gateway or when discovery found nothing.
        """
        base_url = env.get("ANTHROPIC_BASE_URL")
        if not self._gateway or not base_url:
            return {}
        if self._gateway_vocabulary is None:
            access = self._prepared_cli.model_access if self._prepared_cli is not None else None
            if access is not None:
                try:
                    token = await run_sync_on_thread(access.credential)
                except Exception:  # noqa: BLE001 - credential errors may contain secrets.
                    logger.warning("claude-sdk: gateway model discovery credential unavailable")
                    return {}
                self._gateway_vocabulary = await run_sync_on_thread(
                    _gateway_model_vocabulary, base_url, None, api_key=token
                )
            else:
                self._gateway_vocabulary = await run_sync_on_thread(
                    _gateway_model_vocabulary, base_url, auth_command, static_api_key
                )
        assert self._gateway_vocabulary is not None
        for var, model_id in self._gateway_vocabulary.alias_pins.items():
            env.setdefault(var, model_id)
        return self._gateway_vocabulary.model_overrides

    def _install_framework_context_hook(
        self, sdk: _ClaudeSDK, options: SdkOptions, session_key: str
    ) -> None:
        """Read current-turn context even when the SDK reuses its original hooks."""
        hook_matcher = getattr(sdk, "HookMatcher", None)
        if hook_matcher is None:
            return

        async def add_context(
            _payload: object, _tool_use_id: str | None, _context: object
        ) -> _JsonObject:
            receipt = self._pending_framework_context.pop(session_key, None)
            if receipt is None or not receipt.text:
                return {}
            receipt.injected = True
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": receipt.text,
                }
            }

        hooks = dict(getattr(options, "hooks", None) or {})
        hooks.setdefault("UserPromptSubmit", []).append(hook_matcher(hooks=[add_context]))
        options.hooks = hooks

    def _install_safety_check_retry_hook(
        self, sdk: _ClaudeSDK, options: SdkOptions, session_key: str
    ) -> None:
        """Retry a tool call auto mode denied only because its safety check was unavailable.

        Claude Code runs the auto-mode classifier itself and denies the call when the
        classifier cannot be reached. Its ``PermissionDenied`` hook may answer
        ``retry``, which tells the model to call the tool again; the denied call never
        ran, so a retry cannot run it twice. Each retry round waits out a backoff from
        the session's retry policy; calls denied in the same model step share it. When
        the rounds run out, the query is stopped so the model does not follow the
        denial's advice to switch to read-only tools, which need the same check.
        """
        hook_matcher = getattr(sdk, "HookMatcher", None)
        if hook_matcher is None or self._permission_mode != "auto":
            return
        policy = self._retry_policy
        # The CLI abandons a hook after its timeout, so no backoff may outlast it.
        hook_timeout = policy.backoff_max_s * 2 + 30.0
        max_delay = hook_timeout - 30.0

        async def retry_unavailable_check(
            payload: object, tool_use_id: str | None, _context: object
        ) -> _JsonObject:
            if not isinstance(payload, dict):
                return {}
            reason = payload.get("reason")
            if not isinstance(reason, str) or not reason.startswith(
                _TRANSIENT_CLASSIFIER_DENIAL_REASONS
            ):
                # A classifier verdict is final.
                return {}
            state = self._clients.get(session_key)
            if state is None or getattr(state.client, "options", options) is not options:
                # A hook of a client this session has since replaced.
                return {}
            # An interrupt aborts the classifier too, which reads as unavailable.
            if state.interrupted or state.safety_check_failure is not None:
                return {}
            tool_name = str(payload.get("tool_name") or "the tool")
            state.safety_check_denied_keys.add(
                _tool_call_key(tool_name, payload.get("tool_input"))
            )
            step = state.safety_check_calls.get(tool_use_id or "")
            loop = asyncio.get_running_loop()
            if tool_use_id not in state.safety_check_retried_ids and (
                loop.time() < state.safety_check_backoff_until
                or (step is not None and step == state.safety_check_round_step)
            ):
                # Calls denied together, or in the round's model step, share its backoff.
                delay = max(0.0, state.safety_check_backoff_until - loop.time())
            else:
                if state.safety_check_retries >= policy.max_retries:
                    self._stop_query_for_safety_check(session_key, state, tool_name)
                    return {}
                state.safety_check_retries += 1
                attempt = state.safety_check_retries
                delay = min(policy.compute_backoff_delay(retry_index=attempt), max_delay)
                state.safety_check_backoff_until = loop.time() + delay
                state.safety_check_round_step = step
                state.safety_check_round_call = tool_use_id
                logger.warning(
                    "Auto-mode safety check unavailable for %s; retry %d/%d in %.1fs "
                    "(session %s): %s",
                    tool_name,
                    attempt,
                    policy.max_retries,
                    delay,
                    session_key,
                    reason,
                )
                if self._tool_retry_notifier is not None:
                    self._tool_retry_notifier(
                        tool_name,
                        attempt + 1,
                        policy.max_retries + 1,
                        round(delay, 2),
                        "safety_check_unavailable",
                        f"Waiting for Claude Code's auto-mode safety check to approve "
                        f"{tool_name}; the check is temporarily unavailable "
                        "(for example, rate limited).",
                    )
            with suppress(TimeoutError):
                await asyncio.wait_for(state.interrupt_requested.wait(), timeout=delay)
            if state.interrupted or state.safety_check_failure is not None:
                return {}
            if tool_use_id:
                state.safety_check_retried_ids.add(tool_use_id)
            return {"hookSpecificOutput": {"hookEventName": "PermissionDenied", "retry": True}}

        async def refill_after_run(
            payload: object, _tool_use_id: str | None, _context: object
        ) -> _JsonObject:
            # Post-tool hooks fire only for calls that ran, whatever their result.
            if not isinstance(payload, dict):
                return {}
            state = self._clients.get(session_key)
            if state is None or getattr(state.client, "options", options) is not options:
                return {}
            key = _tool_call_key(str(payload.get("tool_name") or ""), payload.get("tool_input"))
            if key in state.safety_check_denied_keys:
                # The check approved a call it could not judge before.
                state.safety_check_denied_keys.discard(key)
                state.safety_check_retries = 0
            return {}

        async def refuse_after_stop(
            _payload: object, _tool_use_id: str | None, _context: object
        ) -> _JsonObject:
            # Stopping the query is asynchronous; no tool may start in the meantime.
            state = self._clients.get(session_key)
            if state is None or state.safety_check_failure is None:
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": state.safety_check_failure,
                }
            }

        hooks = dict(getattr(options, "hooks", None) or {})
        hooks.setdefault("PermissionDenied", []).append(
            hook_matcher(timeout=hook_timeout, hooks=[retry_unavailable_check])
        )
        hooks.setdefault("PreToolUse", []).append(hook_matcher(hooks=[refuse_after_stop]))
        for event in ("PostToolUse", "PostToolUseFailure"):
            hooks.setdefault(event, []).append(hook_matcher(hooks=[refill_after_run]))
        options.hooks = hooks

    def _stop_query_for_safety_check(
        self, session_key: str, state: _ClaudeClientState, tool_name: str
    ) -> None:
        """Interrupt the query once safety-check retries run out; the turn reports why."""
        if state.safety_check_failure is not None:
            return
        retries = self._retry_policy.max_retries
        failure = (
            f"Claude Code's auto-mode safety check was still unavailable after {retries} "
            f"{'retry' if retries == 1 else 'retries'}, so {tool_name} did not run. "
            "The check is temporarily unavailable (for example, rate limited); "
            "read-only Omnigent tools need the same check."
        )
        state.safety_check_failure = failure
        # Release sibling calls still waiting out a backoff.
        state.interrupt_requested.set()

        async def interrupt() -> None:
            try:
                await asyncio.wait_for(
                    state.client.interrupt(), timeout=_INTERRUPT_TIMEOUT_SECONDS
                )
            except Exception as exc:  # noqa: BLE001 — fall back to closing the session
                logger.warning(
                    "Claude SDK interrupt after safety-check retries failed for session %s: %s",
                    session_key,
                    exc,
                )
                if state.safety_check_failure is not failure:
                    # The stopped query already ended and a new one started.
                    return
                # As in ``interrupt_session``: a query that may still run is dropped,
                # and the next turn replays history in a fresh client.
                try:
                    await self.close_session(session_key, expected_client=state.client)
                except Exception as close_exc:  # noqa: BLE001 — best-effort cleanup
                    logger.warning(
                        "Claude SDK close after safety-check retries failed for session %s: %s",
                        session_key,
                        close_exc,
                    )

        task = asyncio.get_running_loop().create_task(interrupt())
        self._cancel_close_tasks.add(task)
        task.add_done_callback(self._cancel_close_tasks.discard)

    def _query_tool_executor(
        self, session_key: str, built_options: list[SdkOptions]
    ) -> ToolExecutor | None:
        """The tool executor for the CLI built with ``built_options[0]``, guarded.

        Stopping a query after the safety-check retries run out is asynchronous, so a
        call the CLI starts in the meantime, or after its session was closed, must
        not run.
        """
        tool_executor = self._tool_executor
        if tool_executor is None:
            return None

        async def run_tool(name: str, arguments: ToolArgs) -> ToolResult:
            options = built_options[0]
            state = self._clients.get(session_key)
            if state is None or getattr(state.client, "options", options) is not options:
                return {"error": "This Claude Code session has ended.", "blocked": True}
            if state.safety_check_failure is not None:
                return {"error": state.safety_check_failure, "blocked": True}
            return await tool_executor(name, arguments)

        return run_tool

    def _install_subagent_router_hook(
        self,
        sdk: _ClaudeSDK,
        options: Any,  # type: ignore[explicit-any]  # ClaudeAgentOptions — avoid a hard sdk import
        model: str | None,
    ) -> None:
        """
        Register the in-process subagent-routing ``PreToolUse`` hook.

        The claude-agent-sdk runs hook callbacks in this process, so the
        native hook script's decision logic is imported instead of
        subprocessed. No-op unless the runner advertises a
        ``route-subagent`` endpoint, so unrouted sessions register nothing.

        :param sdk: The ``claude_agent_sdk`` module (or a test double).
        :param options: ``ClaudeAgentOptions`` to mutate.
        :param model: Model this session runs on, sent as the spawn's
            parent model.
        """
        hook_matcher_cls = getattr(sdk, "HookMatcher", None)
        if hook_matcher_cls is None:
            return
        router_dir = subagent_router.discover_router_dir()
        if subagent_router.read_router_endpoint(router_dir) is None:
            return

        async def route_spawn(
            payload: Any,  # type: ignore[explicit-any]  # HookInput TypedDict
            tool_use_id: str | None,  # noqa: ARG001 -- HookCallback signature
            context: Any,  # type: ignore[explicit-any]  # HookContext  # noqa: ARG001 -- HookCallback signature
        ) -> dict[str, Any]:  # type: ignore[explicit-any]  # HookJSONOutput
            if not isinstance(payload, dict):
                return {}
            output = await asyncio.to_thread(
                subagent_router.route_pre_tool_use,
                payload,
                harness="claude-sdk",
                router_dir=router_dir,
                parent_model=model,
            )
            return output or {}

        hooks = dict(getattr(options, "hooks", None) or {})
        entries = list(hooks.get("PreToolUse") or [])
        entries.append(
            hook_matcher_cls(
                matcher=subagent_router.AGENT_TOOL_MATCHER,
                # Strictly outside the router call's own HTTP budget: equal
                # numbers let the SDK cancel the hook at the same instant its
                # request gives up, so the fail-open branch never ran.
                timeout=subagent_router.HOOK_TIMEOUT_S,
                hooks=[route_spawn],
            )
        )
        hooks["PreToolUse"] = entries
        options.hooks = hooks

    def _ask_user_question_enabled(self, sdk: _ClaudeSDK) -> bool:
        """Whether ``AskUserQuestion`` may be exposed to the model.

        True only when BOTH the answer bridge is wired AND the SDK exposes
        ``HookMatcher`` (so the PreToolUse intercept can actually be
        installed). Exposing the tool without the intercept would hang
        headless, so :meth:`_base_tools` and
        :meth:`_install_ask_user_question_hook` gate on this single predicate
        — they can never disagree.
        """
        return (
            self._ask_question_handler is not None
            and getattr(sdk, "HookMatcher", None) is not None
        )

    def _gated_shell_via_os_tool(self) -> bool:
        """Whether policy-gated shell goes through ``sys_os_shell`` instead of native Bash.

        Native Bash runs inside the CLI's sandbox, where it can alter the CLI's own
        configuration after a policy check. ``sys_os_shell`` runs outside that sandbox.
        Opt in with ``OMNIGENT_CLAUDE_SDK_GATED_SHELL_VIA_OS_TOOL_ENABLED=1``; skills that
        interpolate shell output then lose native Bash.
        """
        if (
            os.environ.get("OMNIGENT_CLAUDE_SDK_GATED_SHELL_VIA_OS_TOOL_ENABLED", "").strip()
            != "1"
        ):
            return False
        return getattr(self, "_policy_evaluator", None) is not None

    def _base_tools(self, sdk: _ClaudeSDK) -> list[str]:
        """Native Claude Code tools exposed to the model.

        ``Skill`` and ``ToolSearch`` are always present so MCP tool
        definitions can be discovered on demand. ``AskUserQuestion`` is added
        only when :meth:`_ask_user_question_enabled` — the tool would hang
        headless without the PreToolUse intercept, so it's never exposed
        without the bridge that answers it. OS-environment operations route
        through Omnigent ``sys_os_*`` MCP tools, not the SDK's native
        Bash/Read/Edit/Write.
        """
        tools = ["Skill", "ToolSearch"]
        if self._ask_user_question_enabled(sdk):
            tools.append("AskUserQuestion")
        return tools

    # The SDK awaits hook callbacks with no cap, so this is the human-answer
    # ceiling; it matches the native path's 24h permission-hook timeout.
    _ASK_QUESTION_HOOK_TIMEOUT_S: float = 86400.0

    async def _handle_mcp_elicitation(self, payload: Message) -> Message:
        """Forward CLI-owned MCP prompts through the active Omnigent turn."""
        handler = self._form_elicitation_handler
        if handler is None:
            return {"action": "cancel"}
        try:
            params = ElicitationRequestParams(
                mode=payload.get("mode", "form"),
                message=payload["message"],
                requestedSchema=payload.get("requested_schema"),
                url=payload.get("url"),
                policy_name="claude_sdk_mcp_elicitation" if payload.get("mode") == "url" else None,
            )
            async with asyncio.timeout(self._ASK_QUESTION_HOOK_TIMEOUT_S):
                result = await handler(f"elicit_claude_mcp_{uuid.uuid4().hex}", params)
            return result.model_dump(exclude_none=True)
        except Exception:
            logger.exception("MCP elicitation failed; cancelling the request")
            return {"action": "cancel"}

    def _install_ask_user_question_hook(
        self,
        sdk: _ClaudeSDK,
        options: Any,  # type: ignore[explicit-any]  # ClaudeAgentOptions — avoid a hard sdk import
    ) -> None:
        """
        Register the in-process ``AskUserQuestion`` PreToolUse hook.

        Claude Code's ``AskUserQuestion`` tool would normally open a terminal
        picker — impossible under the headless SDK. This hook intercepts the
        call, routes the questions through the Omnigent elicitation form (the
        clickable card the web UI renders), and returns the user's selections
        via ``updatedInput`` so Claude reports them as the tool result.

        Allowing from PreToolUse skips ``can_use_tool``, so the hook runs the
        TOOL_CALL policy check itself before showing the form.

        No-op unless the adapter has wired an ``_ask_question_handler``; the
        bridge is what reaches the active turn's elicitation round-trip.

        :param sdk: The ``claude_agent_sdk`` module (or a test double).
        :param options: ``ClaudeAgentOptions`` to mutate.
        """
        if not self._ask_user_question_enabled(sdk):
            return
        # Presence is guaranteed by _ask_user_question_enabled; fetch via
        # getattr (not ``sdk.HookMatcher``) because ``HookMatcher`` isn't
        # declared on the _ClaudeSDK protocol.
        hook_matcher_cls = getattr(sdk, "HookMatcher")  # noqa: B009

        def _deny(reason: str) -> dict[str, Any]:  # type: ignore[explicit-any]  # HookJSONOutput
            # Fail closed: a path that can't produce answers denies, so Claude
            # never falls through to a headless native picker that hangs.
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }

        async def handle_ask_user_question(
            payload: Any,  # type: ignore[explicit-any]  # HookInput TypedDict
            tool_use_id: str | None,  # noqa: ARG001 -- HookCallback signature
            context: Any,  # type: ignore[explicit-any]  # HookContext  # noqa: ARG001 -- HookCallback signature
        ) -> dict[str, Any]:  # type: ignore[explicit-any]  # HookJSONOutput
            handler = self._ask_question_handler
            if handler is None or not isinstance(payload, dict):
                # Defensive / can't-happen (exposure is gated on the handler):
                # deny deterministically rather than fall through to consent.
                return _deny("AskUserQuestion unavailable via Omnigent")
            tool_input = payload.get("tool_input") or {}
            # A raised hook reaches the CLI as "no opinion" and falls back to
            # native handling; deny instead. Cancellation still propagates.
            try:
                policy_result = await self._evaluate_tool_call_policy(
                    "AskUserQuestion", tool_input
                )
                if getattr(policy_result, "behavior", None) == "deny":
                    return _deny(
                        getattr(policy_result, "message", "")
                        or "Denied by Omnigent TOOL_CALL policy"
                    )
                updated_input = await handler(tool_input)
            except Exception:
                logger.exception("AskUserQuestion hook failed; denying the call")
                return _deny("AskUserQuestion failed in Omnigent; ask in plain text instead.")
            if isinstance(updated_input, str):
                return _deny(updated_input)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "updatedInput": updated_input,
                }
            }

        hooks = dict(getattr(options, "hooks", None) or {})
        entries = list(hooks.get("PreToolUse") or [])
        entries.append(
            hook_matcher_cls(
                matcher="AskUserQuestion",
                timeout=self._ASK_QUESTION_HOOK_TIMEOUT_S,
                hooks=[handle_ask_user_question],
            )
        )
        hooks["PreToolUse"] = entries
        options.hooks = hooks

    def _install_bash_policy_hook(
        self,
        sdk: _ClaudeSDK,
        options: Any,  # type: ignore[explicit-any]  # ClaudeAgentOptions
    ) -> None:
        """Enforce Bash policies even when Claude skips permission prompts."""
        from omnigent.native.native_policy_hook import (
            evaluation_response_to_hook_output,
            fail_closed_hook_output,
        )

        hook_matcher = getattr(sdk, "HookMatcher", None)
        if hook_matcher is None:
            raise RuntimeError("Native Bash requires SDK PreToolUse hook support")
        consents = _RelayConsents()
        evaluated = _RelayConsents()

        async def gate_bash(payload: object, tool_use_id: str | None, _context: object) -> object:
            agent_id = payload.get("agent_id") if isinstance(payload, dict) else None
            key = json.dumps((agent_id, tool_use_id))
            consents.discard(key)
            evaluated.discard(key)
            if not isinstance(payload, dict) or not isinstance(payload.get("tool_input"), dict):
                return fail_closed_hook_output("PreToolUse", "Invalid Bash tool input")
            try:
                result = await self._evaluate_tool_call_policy("Bash", payload["tool_input"])
            except Exception:
                logger.exception("Bash policy hook failed; denying the call")
                return fail_closed_hook_output("PreToolUse")
            if getattr(result, "behavior", None) == "deny":
                return evaluation_response_to_hook_output(
                    "PreToolUse",
                    {"result": "POLICY_ACTION_DENY", "reason": getattr(result, "message", "")},
                )
            if tool_use_id:
                evaluated.record(key, payload["tool_input"])
                if getattr(result, "behavior", None) == "allow":
                    consents.record(key, payload["tool_input"])
            # Policy approval must leave Claude's own permission rules in force.
            return {}

        hooks = dict(getattr(options, "hooks", None) or {})
        entries = list(hooks.get("PreToolUse") or [])
        entries.append(
            hook_matcher(
                matcher="Bash", timeout=self._ASK_QUESTION_HOOK_TIMEOUT_S, hooks=[gate_bash]
            )
        )
        hooks["PreToolUse"] = entries
        options.hooks = hooks

        permission_gate = getattr(options, "can_use_tool", None)
        if permission_gate is not None:

            async def can_use_tool(
                tool_name: str, tool_input: ToolArgs, perm_ctx: object
            ) -> object:
                if tool_name == "Bash":
                    tool_use_id = getattr(perm_ctx, "tool_use_id", None)
                    key = json.dumps((getattr(perm_ctx, "agent_id", None), tool_use_id))
                    # Another hook can rewrite input after our policy evaluation.
                    if tool_use_id and evaluated.consume(key, tool_input):
                        if consents.consume(key, tool_input):
                            from claude_agent_sdk import PermissionResultAllow

                            return PermissionResultAllow()
                        return await self._can_use_tool_for_permission(
                            tool_name, tool_input, perm_ctx
                        )
                return await permission_gate(tool_name, tool_input, perm_ctx)

            options.can_use_tool = can_use_tool

    async def _can_use_tool_for_permission(
        self,
        tool_name: str,
        tool_input: ToolArgs,
        perm_ctx: object,
    ) -> object:
        """
        Route a Claude SDK permission request through the Omnigent elicitation system.

        Called when Claude requests permission. Bypass mode or an absent
        elicitation handler allows without prompting. Bash reaches this
        method directly because its PreToolUse hook already evaluated policy.

        :param tool_name: Name of the tool Claude wants to call,
            e.g. ``"Bash"``.
        :param tool_input: Arguments dict for the tool call,
            e.g. ``{"command": "ls -la"}``.
        :param perm_ctx: :class:`claude_agent_sdk.ToolPermissionContext`
            carrying ``tool_use_id`` (the SDK-assigned id for this specific
            invocation), ``agent_id`` (non-None inside sub-agents), and
            ``suggestions`` (permission hints from the CLI). Used here for
            diagnostic logging so unexpected permission requests are traceable.
        :returns: :class:`claude_agent_sdk.PermissionResultAllow` when the
            user approves, or :class:`claude_agent_sdk.PermissionResultDeny`
            with a ``message`` when they deny.
        """
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        tool_use_id: str | None = getattr(perm_ctx, "tool_use_id", None)
        logger.debug(
            "permission request: tool=%s tool_use_id=%s",
            tool_name,
            tool_use_id,
        )
        if self._permission_mode == "bypassPermissions" or self._elicitation_handler is None:
            return PermissionResultAllow()
        allowed = await self._elicitation_handler(tool_name, tool_input)
        if allowed:
            return PermissionResultAllow()
        return PermissionResultDeny(message="Denied via Omnigent elicitation")

    async def _evaluate_tool_call_policy(
        self,
        tool_name: str,
        tool_input: ToolArgs,
    ) -> object | None:
        """
        Run a pre-execution TOOL_CALL policy evaluation for one tool call.

        This is the policy half of the ``can_use_tool`` gate. It exists
        so connector-native MCP tools — ones injected by the Claude Agent
        SDK / claude.ai connector layer (e.g. ``mcp__github__*``,
        ``mcp__atlassian__*``) that are NOT part of the agent spec's
        ``mcp_servers`` and execute INSIDE the CLI subprocess — get
        evaluated against Omnigent TOOL_CALL-phase policies BEFORE they
        run. Without this gate those calls bypass policy entirely (the
        executor only OBSERVES them in the message stream, which posts no
        policy event).

        Double-evaluation guard: Omnigent's OWN tools are exposed as the
        single ``omnigent`` SDK MCP server (the model sees
        ``mcp__omnigent__*``). When the model calls one, the SDK wrapper
        routes it back through Omnigent's dispatch bridge
        (``_stable_tool_executor`` -> ``TurnContext.dispatch_tool`` ->
        ``action_required``), and the runner re-dispatches it via
        ``ProxyMcpManager``, which enforces TOOL_CALL + TOOL_RESULT
        policies server-side before forwarding to ``/mcp/execute``
        (see ``omnigent/runner/app.py`` "All tool calls go through AP:/mcp
        ... which enforces TOOL_CALL + TOOL_RESULT policies server-side").
        Spec-declared MCP tools are surfaced through that same
        ``mcp__omnigent__*`` server, so they are covered there too.
        Evaluating ``mcp__omnigent__*`` here as well would double-count
        the same call (and could double-charge a cost-budget checkpoint),
        so we SKIP that prefix and only gate the connector-native /
        out-of-band tools the dispatch path never sees.

        :param tool_name: Full SDK tool name, e.g.
            ``"mcp__github__issue_write"``.
        :param tool_input: Arguments dict for the tool call.
        :returns: :class:`claude_agent_sdk.PermissionResultDeny` when a
            policy denies the call. ``POLICY_ACTION_ASK`` is normally
            collapsed to a hard ALLOW/DENY by the server-side
            ``/policies/evaluate`` route. If a raw ASK reaches this callback
            (for example from a read-only evaluation path), this hook runs the
            existing Omnigent elicitation handler before returning
            :class:`claude_agent_sdk.PermissionResultAllow` or DENY; without
            a handler it fails closed. Returns ``None`` when the call should
            be allowed to proceed (no policy evaluator wired, an
            ``mcp__omnigent__*`` tool already gated on the dispatch path, or
            an ALLOW / no-match verdict). Returning ``None`` lets the caller
            fall through to its remaining gate logic (elicitation) without
            forcing an allow.
        """
        _policy_eval = getattr(self, "_policy_evaluator", None)
        if _policy_eval is None:
            return None
        # Omnigent's own tools are already TOOL_CALL-gated server-side via
        # the dispatch bridge / ProxyMcpManager — don't evaluate them twice.
        if tool_name.startswith(_OMNIGENT_MCP_PREFIX):
            return None
        _verdict = await _policy_eval(
            "PHASE_TOOL_CALL",
            {"name": tool_name, "arguments": tool_input},
        )
        _action = getattr(_verdict, "action", None)
        if _action in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"):
            # ALLOW / no-match — fall through (caller decides whether to also
            # run the human-consent elicitation gate).
            return None
        if _action == "POLICY_ACTION_ASK":
            from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

            reason = _verdict.reason or "Approval required by Omnigent TOOL_CALL policy"
            if self._elicitation_handler is None:
                logger.warning(
                    "TOOL_CALL policy ASK had no elicitation handler; denying tool=%s reason=%s",
                    tool_name,
                    reason,
                )
                return PermissionResultDeny(message=reason)
            logger.info("TOOL_CALL policy requested approval tool=%s reason=%s", tool_name, reason)
            if await self._elicitation_handler(tool_name, tool_input):
                return PermissionResultAllow()
            return PermissionResultDeny(message=reason)
        if _action == "POLICY_ACTION_DENY":
            from claude_agent_sdk import PermissionResultDeny

            reason = _verdict.reason or "Denied by Omnigent TOOL_CALL policy"
            logger.info("TOOL_CALL policy denied tool=%s reason=%s", tool_name, reason)
            return PermissionResultDeny(message=reason)
        from claude_agent_sdk import PermissionResultDeny

        reason = f"Unexpected Omnigent TOOL_CALL policy verdict: {_action!r}"
        logger.warning("TOOL_CALL policy failed closed tool=%s reason=%s", tool_name, reason)
        return PermissionResultDeny(message=reason)

    async def _can_use_tool_gate(
        self,
        tool_name: str,
        tool_input: ToolArgs,
        perm_ctx: object,
    ) -> object:
        """
        Unified ``options.can_use_tool`` callback for the claude-sdk path.

        Composes two independent gates, in order:

        1. **TOOL_CALL policy** (when a ``_policy_evaluator`` is
           wired): a hard DENY short-circuits to
           :class:`~claude_agent_sdk.PermissionResultDeny`. Claude only calls
           this callback for permission prompts; native Bash uses a separate
           PreToolUse policy hook to cover calls Claude approves automatically.
        2. **Human-consent elicitation** (only when the permission mode is
           NOT ``bypassPermissions`` and an elicitation handler is wired):
           the pre-existing per-tool approval prompt. Under
           ``bypassPermissions`` this step is skipped entirely, so the
           model still acts autonomously for anything policy allows.

        :param tool_name: Full SDK tool name, e.g. ``"Bash"`` or
            ``"mcp__github__issue_write"``.
        :param tool_input: Arguments dict for the tool call.
        :param perm_ctx: :class:`claude_agent_sdk.ToolPermissionContext`.
        :returns: A :class:`~claude_agent_sdk.PermissionResult`.
        """
        if tool_name.startswith(_OMNIGENT_MCP_PREFIX) and self._server_reviews_automation(
            tool_name.removeprefix(_OMNIGENT_MCP_PREFIX)
        ):
            from claude_agent_sdk import PermissionResultAllow

            return PermissionResultAllow()
        policy_result = await self._evaluate_tool_call_policy(tool_name, tool_input)
        if policy_result is not None:
            # Hard DENY from policy — block before execution.
            return policy_result
        return await self._can_use_tool_for_permission(tool_name, tool_input, perm_ctx)

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Run one turn via the Claude Agent SDK.

        The SDK receives the latest user message as a prompt and runs its full
        agent loop (which may include multiple internal tool calls).  We
        observe the message stream and yield ExecutorEvents for the Session
        to record in History. The turn's terminal event also bills any calls
        that summarized a restored history.
        """
        billing = _SummaryBilling()
        billed = False
        report_unterminated_usage = unterminated_turn_usage_reporter()
        events = self._run_turn_events(messages, tools, system_prompt, config, billing)
        try:
            async with aclosing(events):
                async for event in events:
                    if isinstance(event, (TurnComplete, TurnCancelled, ExecutorError)):
                        event.usage = billing.merged_into(event.usage)
                        billed = True
                    yield event
        except BaseException:
            # Cancelled or abandoned with no terminal event, e.g. by a watchdog.
            if not billed and billing.usage:
                report_unterminated_usage(cast(ExecutorUsage, billing.merged_into(None)))
            raise

    async def _run_turn_events(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None,
        billing: _SummaryBilling,
    ) -> AsyncGenerator[ExecutorEvent, None]:
        """The events of :meth:`run_turn`, before summarizer usage is billed."""
        sdk = cast(_ClaudeSDK, _ensure_sdk())
        from claude_agent_sdk.types import StreamEvent as _StreamEvent

        cfg = config or ExecutorConfig()
        try:
            reasoning_effort = validate_effort(
                cfg.extra.get("reasoning_effort"), "Claude Agent SDK", CLAUDE_EFFORTS
            )
        except ValueError as exc:
            yield ExecutorError(message=describe_exception(exc), retryable=False)
            return

        session_key = self._session_key(messages)
        if cfg.factory_role_automation is not None:
            self._factory_role_automation = cfg.factory_role_automation
        crashed_reason = self._crashed_sessions.get(session_key)
        if crashed_reason is not None:
            yield ExecutorError(
                message=(
                    "Claude SDK session crashed and cannot continue in this Session. "
                    f"Start a new Session. Cause: {crashed_reason}"
                )
            )
            return
        await self._evict_terminated_client(session_key)
        resume_session = session_key in self._clients
        # A live client already holds earlier turns, so only new input is delivered.
        messages = await self._deliver_large_text_uploads(
            messages, tools, cfg, latest_only=resume_session
        )
        # Set only when this turn launches a client that replays the history.
        replay_budget: int | None = None
        if resume_session:
            prompt = self._build_prompt(
                messages,
                resume_session=True,
                after_interrupt=self._clients[session_key].interruption_marker_pending,
            )
        else:
            replay_budget = await self._replay_budget(messages, cfg)
            prompt = self._build_prompt(
                messages, resume_session=False, history_token_budget=replay_budget
            )
        if not prompt:
            # Resumed sessions can have nothing new to say; signal turn
            # completion with no assistant text instead of an empty string.
            yield TurnComplete(response=None)
            return

        state = self._clients.get(session_key)
        if state is not None and prompt == "/compact" and state.mcp_control_timed_out:
            # The busy CLI would hold the command, and a new one has nothing to compact.
            yield ExecutorError(message=_MCP_BUSY_COMPACT_MESSAGE)
            return
        if state is not None and prompt != "/compact":
            # Effort is a launch option, and a CLI busy with a timed-out MCP reconnect
            # holds the prompt. Rebuild with history for conversational turns, but let
            # /compact operate on the existing client's context.
            rebuild = state.effort != reasoning_effort or state.mcp_control_timed_out
            if not rebuild:
                try:
                    rebuild = not await self._reconnect_signed_in_mcp_servers(state)
                except asyncio.CancelledError:
                    self._evict_client_on_cancel(session_key, expected_client=state.client)
                    raise
            if rebuild:
                await self._close_live_client(session_key, expected_client=state.client)
                resume_session = False
                messages = await self._deliver_large_text_uploads(messages, tools, cfg)
                replay_budget = await self._replay_budget(messages, cfg)
                prompt = self._build_prompt(
                    messages, resume_session=False, history_token_budget=replay_budget
                )

        from omnigent.harnesses.claude_native.bridge import (
            MANAGED_MCP_RELAY_MISSING_WARNING,
            managed_mcp_relay_configured,
        )
        from omnigent.onboarding.ambient import claude_code_managed_mcp_present

        # Create MCP server config for Omnigent tools. The SDK's
        # ``McpServerConfig`` union is opaque to us — we pass through
        # whatever ``create_sdk_mcp_server`` returns.
        mcp_servers: dict[str, Any] = {}  # type: ignore[explicit-any]
        # Filled once the options exist; the tool guard reads it.
        built_options: list[SdkOptions] = []
        # Tools a new client's CLI reaches through the managed relay entry instead.
        managed_relay_tools: list[ToolSpec] | None = None
        omnigent_tools_reachable = bool(tools)
        managed_mcp = claude_code_managed_mcp_present()
        if tools and managed_mcp:
            # Claude Code refuses --mcp-config while an enterprise MCP config exists.
            if not managed_mcp_relay_configured():
                if session_key not in self._clients:
                    logger.warning(MANAGED_MCP_RELAY_MISSING_WARNING)
            elif self._tool_executor is not None:
                managed_relay_tools = tools
            omnigent_tools_reachable = managed_relay_tools is not None
        elif tools:
            mcp_servers[_OMNIGENT_MCP_SERVER_NAME] = sdk.create_sdk_mcp_server(
                name=_OMNIGENT_MCP_SERVER_NAME,
                version="1.0.0",
                tools=_build_mcp_tools(
                    tools, self._query_tool_executor(session_key, built_options)
                ),
            )
        if omnigent_tools_reachable:
            system_prompt = _augment_system_prompt_for_omnigent_mcp_tools(
                system_prompt,
                tools,
                managed_entry=managed_relay_tools is not None,
            )

        # Build allowed_tools list.  OS-environment operations route
        # through Omnigent ``sys_os_*`` MCP tools rather than the
        # SDK's native Bash/Read/Edit/Write — MCP tools flow through
        # the scaffold's ``dispatch_tool`` path, giving the runner
        # visibility, timeouts, and error recovery.
        #
        # In ``auto`` and ``bypassPermissions`` modes, pre-approve all
        # MCP tools so the agent can act autonomously without a per-call
        # human-consent gate.  ``auto`` still runs background safety
        # checks; ``bypassPermissions`` skips all gates entirely.
        # Other modes use SDK consent; covered Factory automations defer to server review.
        # When ``allowed_tools`` is empty the SDK omits ``--allowedTools``
        # entirely, letting Claude's normal permission flow apply.
        allowed_tools: list[str] = []
        if self._permission_mode in CLAUDE_PREAPPROVED_MODES:
            # Allow all Omnigent MCP tools (no per-call human gate needed)
            for schema in tools:
                raw_tname = schema.get("name")
                # Claude SDK's ``allowed_tools`` requires concrete strings;
                # Omnigent tool schemas always carry a name (see
                # ``Tool.tool_schema``), but defend against malformed specs
                # by skipping unnamed entries rather than producing a
                # bogus ``mcp__omnigent__`` allow-entry.
                if not isinstance(raw_tname, str) or not raw_tname:
                    continue
                allowed_tools.append(f"mcp__omnigent__{raw_tname}")

        # cfg.model > spec model > Databricks default (only on the
        # Databricks-profile gateway path) > None (lets the SDK pick its own
        # default). The neutral generic-provider gateway path never falls back
        # to a ``databricks-*`` model: the Omnigent producer always resolves a
        # concrete model (spec > provider default > catalog default) before
        # spawning, so no ``databricks-*`` default is injected there.
        model = cfg.model or await self._spec_or_default_model()

        # Build env: Databricks gateway settings derived from profile-backed
        # creds. CLAUDECODE removal happens around the subprocess spawn in
        # ``_get_or_create_client`` via ``_unset_env_var`` — setting it to
        # ``""`` here would still leave an empty key in the child env.
        env = dict(self._extra_env)
        env["CLAUDE_AGENT_SDK_CLIENT_APP"] = "omnigent"
        api_key_helper = self._model_auth_helper
        env.pop(_CLAUDE_API_KEY_HELPER_ENV_KEY, None)
        brokered = self._prepared_cli is not None and self._prepared_cli.model_access is not None
        # Windows uses a Python helper instead of POSIX printf.
        api_key_helper, static_api_key = _platform_safe_api_key_helper(api_key_helper)
        # Teach Claude Code this gateway's spellings so no model surface routes
        # to an id the gateway rejects: pins for the family aliases, rewrites
        # for the canonical ids the CLI names itself (the refusal-fallback).
        # No-op off the gateway transport.
        model_overrides = await self._apply_gateway_model_vocabulary(
            env, api_key_helper, static_api_key=static_api_key
        )
        # Translate the spec's host-skill filter into the SDK
        # options. Falls back to ``"all"`` semantics when the
        # field is malformed (the parser already validates, so
        # this is belt-and-suspenders).
        resolved = _resolve_skills_option(self._skills_filter) or _ResolvedSkills(
            skills="all", setting_sources=None
        )
        # With no setting sources the CLI never reads a project's
        # ``disableClaudeAiConnectors`` opt-out and would still auto-fetch the
        # account's connectors; carry the opt-out in the launch settings.
        hermetic = resolved.setting_sources == []
        if hermetic:
            # Claude Code builds older than that setting honor only this knob.
            env[_CLAUDE_CODE_ENABLE_CLAUDEAI_MCP_ENV] = "false"
        from omnigent.mcp_disabled_servers import apply_claude_settings

        settings_payload = apply_claude_settings(
            _claude_settings_payload(
                None if brokered else api_key_helper,
                model_overrides,
                disable_claude_ai_connectors=hermetic,
            ),
            executor="claude-sdk",
            active_harnesses=self._mcp_active_harnesses,
            cwd=self._cwd,
            # The SDK starts the CLI with this process's environment plus *env*.
            env={**os.environ, **env},
            setting_sources=(
                resolved.setting_sources
                if resolved.setting_sources is not None
                else ("user", "project")
            ),
        )
        # Capture stderr from the CLI subprocess for diagnostics
        stderr_lines: list[str] = []

        def _on_stderr(line: str) -> None:
            stderr_lines.append(line)
            logger.debug("Claude CLI stderr: %s", line)

        # Build options.
        #
        # ``skills="all"`` makes the Claude Agent SDK auto-configure
        # the ``Skill`` tool in ``allowed_tools`` and default
        # ``setting_sources`` to ``["user", "project"]`` so the CLI
        # discovers user-installed skills under ``~/.claude/skills/``
        # and project-local skills under ``<cwd>/.claude/skills/``.
        # See ``claude_agent_sdk._internal.transport.subprocess_cli.
        # _apply_skills_defaults`` for the auto-derivation.
        #
        # ``tools`` is the model's BASE tool set; ``allowed_tools``
        # is just a permission filter on it. ``skills="all"`` only
        # adds ``Skill`` to ``allowed_tools`` — to actually expose
        # the tool to the model we have to put it in ``tools`` too.
        # Without this, the SDK passes ``--tools ""`` to the CLI
        # which ZEROS the base set, and the agent never sees a
        # ``Skill`` tool even with ``--allowedTools=Skill`` set
        # (the live regression that makes the agent answer "I
        # don't have a Skill tool exposed in this session").
        #
        # ``--bare`` (formerly in ``extra_args``) is intentionally
        # NOT passed: bare mode skips CLAUDE.md auto-discovery,
        # plugin sync, and auto-memory — exactly the host config
        # users expect to leak through to a ``claude-sdk`` harness
        # they explicitly opted into. ``no-session-persistence``
        # stays because omnigent owns conversation persistence
        # via its own conversation store.
        # Skill interpolation needs Bash, contained with the entire CLI.
        base_tools: list[str] = self._base_tools(sdk)
        if (
            self._prepared_cli is not None
            and self._prepared_cli.sandboxed
            and not self._gated_shell_via_os_tool()
        ):
            base_tools.append("Bash")
        # Bundle skills are exposed via the SDK's plugin mechanism.
        # The bundle's ``<bundle>/skills/<dir>/SKILL.md`` files are
        # discovered as plugin skills (no ``.claude/`` prefix needed
        # under the plugin convention — see plugin discovery test in
        # tests/inner/test_claude_sdk_executor.py). The plugin's
        # ``name`` (and thus the skill-listing prefix) comes from
        # the manifest written at construction time.
        bundle_plugins: list[Any] = []  # type: ignore[explicit-any]  # SdkPluginConfig is a TypedDict — typed Any here to keep the import lazy
        plugin_dir = (
            self._prepared_cli.plugin_dir
            if self._prepared_cli is not None and self._prepared_cli.sandboxed
            else self._bundle_dir
        )
        if plugin_dir is not None and (plugin_dir / "skills").is_dir():
            bundle_plugins.append({"type": "local", "path": str(plugin_dir)})
        if resolved.setting_sources == [] and not self._gateway and not brokered:
            env = {**_claude_user_settings_env(self._cwd), **env}
        max_output_tokens = cfg.extra.get("max_tokens")
        if max_output_tokens is not None:
            max_output_tokens = int(max_output_tokens)
            env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max_output_tokens)
        options_kwargs: dict[str, Any] = {  # type: ignore[explicit-any]  # ClaudeAgentOptions accepts mixed-typed kwargs (str / list / dict / callable / etc.)
            "tools": base_tools,
            "system_prompt": system_prompt or None,
            "mcp_servers": mcp_servers if mcp_servers else {},
            "allowed_tools": allowed_tools,
            "permission_mode": self._permission_mode,
            "max_turns": cfg.extra.get("max_turns"),
            "env": env,
            "settings": settings_payload,
            "stderr": _on_stderr,
            "include_partial_messages": True,
            "skills": resolved.skills,
            "plugins": bundle_plugins,
            "extra_args": {"no-session-persistence": None, "replay-user-messages": None},
            "max_buffer_size": _CLI_STDOUT_LINE_LIMIT_BYTES,
        }
        if self._system_prompt_preset == "claude_code":
            options_kwargs["system_prompt"] = {
                "type": "preset",
                "preset": "claude_code",
                "append": system_prompt,
            }
        # Only forward ``setting_sources`` when explicitly set.
        # ``None`` lets the SDK apply its default
        # (``["user", "project"]`` when ``skills`` is non-None).
        # An empty list — produced by ``"none"`` — is forwarded
        # verbatim so the SDK doesn't auto-default it back to
        # ``["user", "project"]``, which would re-load host
        # skills into the model's system prompt despite
        # ``skills=[]`` (the live regression that prompted this
        # branch).
        if resolved.setting_sources is not None:
            options_kwargs["setting_sources"] = resolved.setting_sources
        if reasoning_effort is not None:
            options_kwargs["effort"] = reasoning_effort
        if (
            max_output_tokens is not None
            and max_output_tokens <= _CLAUDE_CODE_MIN_THINKING_BUDGET_TOKENS
        ):
            options_kwargs["thinking"] = {"type": "disabled"}
        # Databricks opus/fable endpoints reject thinking.type="enabled"
        # (HTTP 400); they require "adaptive" instead (those tiers are
        # adaptive-only). Sonnet is fine, so scope to those tiers only.
        # This is Databricks-specific: it is gated on the ``databricks-
        # claude-opus-`` / ``databricks-claude-fable-`` model prefixes (and
        # their ``system.ai.`` Unity Catalog spellings), so it never fires
        # for a generic gateway model.
        if (
            self._gateway
            and isinstance(model, str)
            and model.startswith(DATABRICKS_CLAUDE_ADAPTIVE_THINKING_PREFIXES)
            and "thinking" not in options_kwargs
        ):
            # display="summarized" so Opus 4.7+ / Fable streams thinking text
            # (their default is "omitted").
            options_kwargs["thinking"] = {"type": "adaptive", "display": "summarized"}
        options = sdk.ClaudeAgentOptions(**options_kwargs)
        built_options.append(options)
        if self._cli_path:
            options.cli_path = self._cli_path
        if model:
            options.model = model
        if self._cwd:
            options.cwd = self._cwd
        # The permission callback only handles calls Claude would prompt for.
        # Bash also needs PreToolUse policy enforcement in every mode.
        if (
            getattr(self, "_policy_evaluator", None) is not None
            or self._elicitation_handler is not None
        ):
            options.can_use_tool = self._can_use_tool_gate

        self._install_subagent_router_hook(sdk, options, model)
        self._install_framework_context_hook(sdk, options, session_key)
        self._install_safety_check_retry_hook(sdk, options, session_key)
        self._install_ask_user_question_hook(sdk, options)
        if "Bash" in base_tools:
            self._install_bash_policy_hook(sdk, options)

        # Log the full configuration for debugging
        logger.info(
            "ClaudeSDKExecutor: model=%s, gateway=%s, base_url=%s, tools=%d, thinking=%r, "
            "system_prompt_preset=%s",
            model or "(default)",
            self._gateway,
            env.get("ANTHROPIC_BASE_URL", "(not set)"),
            len(tools),
            options_kwargs.get("thinking"),
            self._system_prompt_preset or "custom",
        )

        # Run the query, streaming events as they arrive.
        # The SDK manages its own tool-call loop internally (via MCP).
        # We observe the message stream and yield ExecutorEvents so the
        # CLI can render text chunks and tool-call progress in real time.
        response_text = ""
        turn_usage: dict[str, Any] | None = None  # type: ignore[explicit-any]
        # The concrete model the SDK reports on its assistant messages, e.g.
        # ``"claude-opus-4-8"``. Captured from the stream because the resolved
        # config ``model`` is ``None`` when the spec pins none and the gateway
        # picks a default internally — this is then forwarded in ``turn_usage``
        # so the server can price the turn. ``None`` until an assistant message
        # carrying a model arrives.
        observed_model: str | None = None
        system_diagnostics: list[str] = []
        terminal_error: str | None = None
        terminal_auth_failure = False
        auth_remediation = self._provider_auth_hint()
        compaction_occurred: bool = False

        # Track in-flight tool calls so we can emit ToolCallComplete
        # with the tool name and duration when results arrive.
        pending_tools: dict[str, tuple[str, float]] = {}  # id → (name, start_mono)

        # Track whether we've received any StreamEvent messages.
        # When True, we skip text/tool events from AssistantMessage to
        # avoid double-emitting (the SDK sends both StreamEvents AND
        # the complete AssistantMessage for the same content).
        got_stream_events = False

        # Usage of the most recent main-session API call. One user turn can
        # drive many calls (the SDK's tool loop), and ``ResultMessage.usage``
        # sums them all, so it counts the resent history once per call. Window
        # fill is the LAST call's prompt plus its reply. Streaming providers
        # report a call via ``message_start`` (prompt) and ``message_delta``
        # (final output); non-streaming ones via the completed
        # ``AssistantMessage.usage``. Subagent calls never count. ``None``
        # until the first call is observed.
        last_call_usage: dict[str, Any] | None = None  # type: ignore[explicit-any]
        # The streamed main-session call that ``message_delta`` completes;
        # ``None`` when its ``message_start`` carried no usage.
        open_main_call: dict[str, Any] | None = None  # type: ignore[explicit-any]

        def _build_compaction_complete_event() -> ExecutorEvent | None:
            from omnigent.inner.executor import CompactionComplete

            compacted_messages = transcript.checkpoint_since(compaction_generation)
            if not compacted_messages:
                logger.warning(
                    "Claude compaction has no complete streamed checkpoint "
                    "(session=%s); preserving full server history.",
                    session_key,
                )
                return None
            compaction_tokens = transcript.token_count
            if turn_usage is not None:
                compaction_tokens = turn_usage.get("context_tokens", 0) or compaction_tokens
            return CompactionComplete(
                summary="[Claude Code compaction — context was compacted]",
                token_count=compaction_tokens,
                model=observed_model or model,
                compacted_messages=compacted_messages,
            )

        # Opening a client rewrites its options in place; summarizers start from the originals.
        summary_base_options = copy.copy(options)
        summary_base_options.env = dict(getattr(options, "env", None) or {})
        client_state = await self._open_client(
            sdk,
            session_key=session_key,
            options=options,
            model=model,
            static_api_key=static_api_key,
            prepare_cli=managed_mcp or brokered,
            relay_tools=managed_relay_tools if managed_mcp else None,
        )
        client = client_state.client
        runtime_connection = client_state.runtime_connection

        # ── LLM_REQUEST policy evaluation ────────────────────────
        # If the executor adapter installed a ``_policy_evaluator``
        # callback, call it with the request data so the Omnigent server
        # can evaluate LLM_REQUEST policies before the LLM call.
        _policy_eval = getattr(self, "_policy_evaluator", None)
        if _policy_eval is not None:
            _req_data = _llm_request_policy_data(
                model=model, prompt=prompt, tools_count=len(tools), system_prompt=system_prompt
            )
            _req_verdict = await _policy_eval("PHASE_LLM_REQUEST", _req_data)
            if _req_verdict.action == "POLICY_ACTION_DENY":
                _deny_reason = _req_verdict.reason or "no reason given"
                yield ExecutorError(
                    message=f"LLM call denied by policy: {_deny_reason}",
                    runtime_connection=runtime_connection,
                    preserve_session=self._has_replacement_client(session_key, client),
                )
                return

        if replay_budget is not None:
            from omnigent.inner.executor import (
                CompactionComplete,
                CompactionFailed,
                CompactionStarted,
            )

            latest_user = next(msg for msg in reversed(messages) if msg.get("role") == "user")
            # A cold /compact summarizes the whole history; a turn only what would not fit.
            compact_command = _is_compact_message(latest_user)
            if compact_command or _split_replayed_history(messages, replay_budget)[0]:
                self._interrupted_replays.discard(session_key)
                stopped = self._closed
                try:
                    if not stopped:
                        compaction_task = asyncio.create_task(
                            self._compact_replayed_history(
                                sdk,
                                messages=messages,
                                budget=replay_budget,
                                compact_all=compact_command,
                                session_key=session_key,
                                options=summary_base_options,
                                model=model,
                                static_api_key=static_api_key,
                                managed_mcp=managed_mcp,
                                prepare_cli=managed_mcp or brokered,
                                billing=billing,
                            )
                        )
                        # Registered until the summary ends, so an interrupt in between lands.
                        self._replay_compactions[session_key] = compaction_task
                        try:
                            yield CompactionStarted()
                            try:
                                compaction = await compaction_task
                            except asyncio.CancelledError:
                                current = asyncio.current_task()
                                if current is not None and current.cancelling():
                                    raise
                                compaction = None
                            if (
                                compaction is not None
                                and _policy_eval is not None
                                and not compact_command
                            ):
                                # The turn will send the summary, which its request check never
                                # saw; a denial keeps the trimmed replay it allowed.
                                rebuilt_verdict = await _policy_eval(
                                    "PHASE_LLM_REQUEST",
                                    _llm_request_policy_data(
                                        model=model,
                                        prompt=self._build_prompt(
                                            compaction.messages,
                                            resume_session=False,
                                            history_token_budget=replay_budget,
                                        ),
                                        tools_count=len(tools),
                                        system_prompt=system_prompt,
                                    ),
                                )
                                if rebuilt_verdict.action == "POLICY_ACTION_DENY":
                                    compaction = None
                            if compaction is None:
                                yield CompactionFailed()
                            else:
                                yield CompactionComplete(
                                    summary=compaction.summary,
                                    token_count=sum(
                                        _estimated_replay_tokens(_render_prior_message(message))
                                        for message in compaction.messages
                                    ),
                                    model=billing.model or model,
                                    compacted_messages=[
                                        _checkpoint_item(message)
                                        for message in compaction.messages
                                    ],
                                    # Not stored if a message arrived while the summary ran.
                                    covered_item_id=_input_item_id(latest_user),
                                )
                                prompt = self._build_prompt(
                                    compaction.messages,
                                    resume_session=False,
                                    history_token_budget=replay_budget,
                                )
                        finally:
                            if not compaction_task.done():
                                compaction_task.cancel()
                            if self._replay_compactions.get(session_key) is compaction_task:
                                del self._replay_compactions[session_key]
                        stopped = self._closed or session_key in self._interrupted_replays
                        self._interrupted_replays.discard(session_key)
                except BaseException:
                    # Cancelled or closed mid-summary: the unprimed client must not be resumed.
                    self._evict_client_on_cancel(session_key, expected_client=client)
                    raise
                if stopped or compact_command:
                    # The fresh client never received the history, so a later turn must not
                    # resume on it.
                    await self._close_live_client(session_key, expected_client=client)
                    if stopped:
                        yield TurnCancelled(runtime_connection=runtime_connection)
                    else:
                        yield TurnComplete(response=None, runtime_connection=runtime_connection)
                    return

        transcript = client_state.transcript
        compaction_generation = transcript.generation

        framework_context = _current_turn_framework_context(messages)
        self._pending_framework_context[session_key] = framework_context
        if client_state is not None:
            client_state.interrupted = False
            client_state.interrupt_requested.clear()
            client_state.safety_check_retries = 0
            client_state.safety_check_round_step = None
            client_state.safety_check_round_call = None
            client_state.safety_check_backoff_until = 0.0
            client_state.safety_check_calls.clear()
            client_state.safety_check_denied_keys.clear()
            client_state.safety_check_retried_ids.clear()
            client_state.safety_check_failure = None
        try:
            try:
                sdk_prompt: str | AsyncIterator[_JsonObject]
                if isinstance(prompt, list):
                    # Multimodal content blocks — send as a
                    # structured message via the SDK's dict path.
                    sdk_prompt = _multimodal_message_iter(prompt, session_id=session_key)
                else:
                    sdk_prompt = prompt
                await asyncio.wait_for(
                    client.query(sdk_prompt, session_id=session_key),
                    timeout=_QUERY_START_TIMEOUT_SECONDS,
                )
            except TimeoutError as exc:
                raise TimeoutError(
                    f"Claude SDK query start timed out after {int(_QUERY_START_TIMEOUT_SECONDS)}s"
                ) from exc
            if client_state is not None:
                client_state.interruption_marker_pending = False
            message_stream = client.receive_response()
            try:
                while True:
                    next_task = asyncio.ensure_future(anext(message_stream))
                    idle_seconds = 0.0
                    try:
                        while True:
                            done, _ = await asyncio.wait(
                                {next_task}, timeout=_STREAM_IDLE_WARN_SECONDS
                            )
                            if next_task in done:
                                break
                            idle_seconds += _STREAM_IDLE_WARN_SECONDS
                            logger.warning(
                                "Claude SDK response stream has been idle for "
                                "%ds (session %s); still waiting.",
                                int(idle_seconds),
                                session_key,
                            )
                    except BaseException:
                        next_task.cancel()
                        with suppress(BaseException):
                            await next_task
                        raise
                    try:
                        message = next_task.result()
                    except StopAsyncIteration:
                        break
                    if isinstance(message, _StreamEvent):
                        got_stream_events = True
                        stream_evt = cast(_StreamEventObj, message)
                        evt = stream_evt.event
                        evt_type = evt.get("type")

                        if evt_type == "message_start":
                            # Each ``message_start`` opens one API call and
                            # carries its prompt-side usage.
                            msg_obj = evt.get("message")
                            parent_id = getattr(stream_evt, "parent_tool_use_id", None)
                            call_usage = _main_session_call_usage(
                                msg_obj.get("usage") if isinstance(msg_obj, dict) else None,
                                parent_id,
                            )
                            if parent_id is None:
                                open_main_call = call_usage
                            if call_usage is not None:
                                last_call_usage = call_usage
                            continue

                        if evt_type == "message_delta":
                            # Completes the open call's usage with its final
                            # ``output_tokens`` (the reply).
                            delta_usage = evt.get("usage")
                            if (
                                open_main_call is not None
                                and isinstance(delta_usage, dict)
                                and getattr(stream_evt, "parent_tool_use_id", None) is None
                            ):
                                open_main_call.update(
                                    {
                                        key: value
                                        for key, value in delta_usage.items()
                                        if isinstance(value, int) and value > 0
                                    }
                                )
                            continue

                        if evt_type == "content_block_start":
                            block_evt = evt.get("content_block", {})
                            block_type = block_evt.get("type")
                            if block_type == "thinking":
                                # Anchor the ``thinking…`` indicator at the
                                # start of an extended-thinking block.
                                yield ReasoningChunk(
                                    delta="",
                                    event_type="reasoning_started",
                                )
                                continue
                            if block_type == "tool_use":
                                raw_tool_id = block_evt.get("id")
                                # SSE stream events from the SDK should
                                # always carry an ``id`` on tool_use
                                # blocks; skip malformed events rather
                                # than bucketing them under ``""``.
                                if not isinstance(raw_tool_id, str):
                                    continue
                                tool_name = block_evt.get("name", "unknown")
                                # Track the tool for duration / pairing.
                                # The ToolCallRequest itself is emitted
                                # later, when the ``AssistantMessage``
                                # arrives with ``tool_block.input``
                                # populated — at ``content_block_start``
                                # the args have not yet been streamed via
                                # ``input_json_delta`` and the request
                                # would carry ``args={}``, rendering
                                # downstream as ``⏵ Bash()`` with no
                                # visible command. Waiting one event
                                # loses a few ms of "tool call started"
                                # feedback in exchange for correct args.
                                pending_tools[raw_tool_id] = (tool_name, time.monotonic())

                        elif evt_type == "content_block_delta":
                            delta = evt.get("delta", {})
                            delta_type = delta.get("type")
                            if delta_type == "text_delta":
                                text = delta.get("text")
                                if isinstance(text, str) and text:
                                    response_text += text
                                    yield TextChunk(text=text)
                            elif delta_type == "thinking_delta":
                                # Mirror the OpenAI reasoning path so the
                                # ``thinking…`` panel populates live.
                                thinking_text = delta.get("thinking")
                                if isinstance(thinking_text, str) and thinking_text:
                                    yield ReasoningChunk(
                                        delta=thinking_text,
                                        event_type="reasoning_text",
                                    )

                    elif isinstance(message, sdk.AssistantMessage):
                        assistant_msg = cast(_AssistantMessageObj, message)
                        if client_state is not None and self._permission_mode == "auto":
                            step_id = getattr(assistant_msg, "message_id", None)
                            for block in assistant_msg.content:
                                if isinstance(block, sdk.ToolUseBlock):
                                    tool_use = cast(_ToolUseBlockObj, block)
                                    client_state.safety_check_calls[tool_use.id] = step_id
                                    if tool_use.id == client_state.safety_check_round_call:
                                        client_state.safety_check_round_step = step_id
                        # Capture the concrete model the SDK used (the resolved
                        # config ``model`` is None when the spec pins none).
                        _am_model = concrete_reported_model(getattr(assistant_msg, "model", None))
                        if _am_model is not None:
                            observed_model = _am_model
                        if not got_stream_events and not getattr(assistant_msg, "error", None):
                            # Without streaming, the completed message is the
                            # only per-call usage (SDKs that expose it).
                            call_usage = _main_session_call_usage(
                                getattr(assistant_msg, "usage", None),
                                getattr(assistant_msg, "parent_tool_use_id", None),
                            )
                            if call_usage is not None:
                                last_call_usage = call_usage
                        if getattr(assistant_msg, "error", None):
                            # A failed API call (e.g. an apiKeyHelper that printed no
                            # token) arrives as a ``<synthetic>`` message whose text is
                            # the error, not a reply. The is_error ResultMessage that
                            # follows fails the turn.
                            pass
                        elif got_stream_events:
                            # StreamEvents already emitted text. Emit the
                            # ToolCallRequest here, once the full
                            # ``tool_block.input`` has assembled — see the
                            # note in the ``content_block_start`` branch
                            # above for why this is deferred.
                            for block in assistant_msg.content:
                                if isinstance(block, sdk.ToolUseBlock):
                                    tool_block = cast(_ToolUseBlockObj, block)
                                    if tool_block.id not in pending_tools:
                                        pending_tools[tool_block.id] = (
                                            tool_block.name,
                                            time.monotonic(),
                                        )
                                    yield ToolCallRequest(
                                        name=tool_block.name,
                                        args=tool_block.input,
                                        # Thread the SDK's
                                        # ``tool_use_id`` through
                                        # so downstream consumers
                                        # (notably the new harness
                                        # contract's
                                        # :class:`ExecutorAdapter`)
                                        # can pair this request
                                        # with the matching
                                        # :class:`ToolCallComplete`
                                        # by call_id.
                                        metadata=_tool_call_metadata(tool_block),
                                    )
                        else:
                            # No streaming — emit events from the full message.
                            for block in assistant_msg.content:
                                if isinstance(block, sdk.TextBlock):
                                    text_block = cast(_TextBlockObj, block)
                                    response_text += text_block.text
                                    yield TextChunk(text=text_block.text)
                                elif isinstance(block, sdk.ThinkingBlock):
                                    thinking_block = cast(_ThinkingBlockObj, block)
                                    # Non-streaming counterpart of the
                                    # ``thinking_delta`` path above.
                                    if thinking_block.thinking:
                                        yield ReasoningChunk(
                                            delta="",
                                            event_type="reasoning_started",
                                        )
                                        yield ReasoningChunk(
                                            delta=thinking_block.thinking,
                                            event_type="reasoning_text",
                                        )
                                elif isinstance(block, sdk.ToolUseBlock):
                                    tool_block = cast(_ToolUseBlockObj, block)
                                    pending_tools[tool_block.id] = (
                                        tool_block.name,
                                        time.monotonic(),
                                    )
                                    yield ToolCallRequest(
                                        name=tool_block.name,
                                        args=tool_block.input,
                                        metadata=_tool_call_metadata(tool_block),
                                    )

                    elif isinstance(message, sdk.UserMessage):
                        # Tool results come back as UserMessages containing
                        # ToolResultBlocks.  Match each back to its request.
                        user_msg = cast(_UserMessageObj, message)
                        content = user_msg.content
                        if isinstance(content, list):
                            for block in content:
                                if isinstance(block, sdk.ToolResultBlock):
                                    result_block = cast(_ToolResultBlockObj, block)
                                    tool_name, start = pending_tools.pop(
                                        result_block.tool_use_id,
                                        ("unknown", time.monotonic()),
                                    )
                                    if client_state is not None:
                                        client_state.safety_check_calls.pop(
                                            result_block.tool_use_id, None
                                        )
                                    duration_ms = (time.monotonic() - start) * 1000
                                    classification = classify_tool_result(
                                        result_block.content,
                                        fallback_to_string=bool(result_block.is_error),
                                    )
                                    status = classification.status
                                    error = classification.error
                                    if result_block.is_error and not error:
                                        status = ToolCallStatus.ERROR
                                        error = "tool error"
                                    yield ToolCallComplete(
                                        name=tool_name,
                                        status=status,
                                        result=result_block.content,
                                        error=error,
                                        duration_ms=duration_ms,
                                        # Same rationale as the
                                        # ToolCallRequest above —
                                        # the call_id is the only
                                        # thing the adapter can
                                        # use to pair this output
                                        # back to its function_call.
                                        metadata={"call_id": result_block.tool_use_id},
                                    )

                    elif isinstance(message, sdk.ResultMessage):
                        result_msg = cast(_ResultMessageObj, message)
                        logger.info(
                            "Claude CLI result received (is_error=%s)",
                            getattr(result_msg, "is_error", None),
                        )
                        if getattr(result_msg, "is_error", None):
                            # Harness-level failure (e.g. expired login). Surface
                            # as an executor error rather than assistant content.
                            errors = getattr(result_msg, "errors", None)
                            error_messages = (
                                [
                                    error.strip()
                                    for error in errors
                                    if isinstance(error, str) and error.strip()
                                ]
                                if isinstance(errors, list)
                                else []
                            )
                            subtype = getattr(result_msg, "subtype", None)
                            failure_text = (
                                "; ".join(error_messages)
                                or result_msg.result
                                or (
                                    subtype
                                    if isinstance(subtype, str) and subtype != "success"
                                    else None
                                )
                                or "claude-sdk harness error"
                            )
                            logger.error(
                                "claude-sdk ResultMessage is_error=True for agent %r: %s",
                                self._agent_name,
                                failure_text,
                            )
                            error_status = getattr(result_msg, "api_error_status", None)
                            # A rejected credential can arrive with text that names no auth
                            # failure (an apiKeyHelper that minted no token), so the status
                            # counts too.
                            # The model signer refused the request body; no credential
                            # change fixes it, so it gets no auth advice.
                            signing_rejected = SIGNING_REJECTED_ERROR_CODE in failure_text
                            rejected = error_status in {401, 403} and not signing_rejected
                            terminal_auth_failure = not signing_rejected and (
                                rejected or is_claude_auth_failure_text(failure_text)
                            )
                            # Keep the next step in the message too: the REPL and
                            # SDK stream render only code/message.
                            failure_line = failure_text.rstrip(_TRAILING_PUNCTUATION)
                            if signing_rejected:
                                terminal_error = (
                                    "Claude SDK model request refused by the model signing policy"
                                    f" (status={error_status}): {failure_line}."
                                )
                            elif rejected:
                                terminal_error = (
                                    "Claude SDK provider authentication failed"
                                    f" (status={error_status}): {failure_line}. {auth_remediation}"
                                )
                            elif terminal_auth_failure:
                                terminal_error = f"{failure_line}. {auth_remediation}"
                            else:
                                terminal_error = failure_text
                        elif not response_text and result_msg.result:
                            response_text = result_msg.result
                        raw_usage = getattr(result_msg, "usage", None)
                        if isinstance(raw_usage, dict) and raw_usage:
                            # ``ResultMessage.usage`` is CUMULATIVE across every
                            # API call in the turn. Keep it for billing
                            # (``input``/``output``/``total`` and the cache
                            # buckets) — that's the correct sum to price.
                            in_tok = raw_usage.get("input_tokens") or 0
                            out_tok = raw_usage.get("output_tokens") or 0
                            # ``context_tokens`` is window FILL, not a billing
                            # sum: the last main-session call's prompt and
                            # reply. A turn total equals one call only when the
                            # turn made one call (``num_turns`` counts the
                            # tool loop's iterations).
                            context_tokens: int | None = None
                            if last_call_usage is not None:
                                context_tokens = _call_context_tokens(last_call_usage)
                            elif (
                                getattr(result_msg, "num_turns", None) == 1
                                and not compaction_occurred
                            ):
                                context_tokens = _call_context_tokens(raw_usage)
                            elif client_state is not None and not compaction_occurred:
                                # A multi-call total is not a measurement: keep
                                # the previous reading rather than inflate it.
                                context_tokens = client_state.last_context_tokens
                            turn_usage = {
                                "input_tokens": in_tok,
                                "output_tokens": out_tok,
                                "total_tokens": in_tok + out_tok,
                                **(
                                    {"context_tokens": context_tokens}
                                    if context_tokens is not None
                                    else {}
                                ),
                                **{
                                    k: v
                                    for k, v in raw_usage.items()
                                    if k
                                    not in (
                                        "input_tokens",
                                        "output_tokens",
                                        "context_tokens",
                                    )
                                },
                                # Harness-reported model for cost pricing: prefer the SDK's
                                # observed_model (config model is None when no model is pinned).
                                "model": observed_model or model,
                            }

                    elif isinstance(message, sdk.SystemMessage):
                        system_msg = cast(_SystemMessageObj, message)
                        subtype = system_msg.subtype
                        data = system_msg.data

                        if subtype == "init":
                            from omnigent.mcp_disabled_servers import claude_loaded_anyway

                            for name in claude_loaded_anyway(
                                _init_mcp_server_names(data),
                                active_harnesses=self._mcp_active_harnesses,
                            ):
                                logger.warning("mcp_disabled_server_not_applied server=%s", name)

                        if subtype == "api_retry":
                            error_status = data.get("error_status")
                            retry_error = data.get("error", "unknown_error")
                            attempt = data.get("attempt")
                            max_retries = data.get("max_retries")
                            retry_delay_ms = data.get("retry_delay_ms")
                            diagnostic = (
                                "Claude CLI API retry"
                                f" {attempt}/{max_retries}: {retry_error}"
                                f" (status={error_status}, retry_delay_ms={retry_delay_ms})"
                            )
                            system_diagnostics.append(diagnostic)
                            logger.warning(diagnostic)

                            if (
                                error_status in {401, 403}
                                or retry_error == "authentication_failed"
                            ):
                                terminal_error = (
                                    "Claude SDK provider authentication failed"
                                    f" ({retry_error}, status={error_status}). "
                                    f"{auth_remediation}"
                                )
                                terminal_auth_failure = True
                                break

                            if error_status == 404:
                                if self._gateway:
                                    endpoint_hint = (
                                        "Check ANTHROPIC_BASE_URL / gateway endpoint "
                                        "configuration."
                                    )
                                else:
                                    endpoint_hint = "Check ANTHROPIC_BASE_URL configuration."
                                terminal_error = (
                                    "Claude SDK provider endpoint was not found "
                                    f"({retry_error}, status={error_status}). "
                                    f"{endpoint_hint}"
                                )
                                terminal_auth_failure = False
                                break
                        elif (
                            (subtype == "status" and data.get("status") == "compacting")
                            or subtype == "compact_boundary"
                            or data.get("compact_result") == "success"
                        ):
                            # A call from before compaction no longer measures the window.
                            last_call_usage = None
                            open_main_call = None
                            if not compaction_occurred:
                                compaction_occurred = True
                                from omnigent.inner.executor import CompactionStarted

                                yield CompactionStarted()
                        else:
                            logger.info("Claude CLI system message: %s", data)
            finally:
                # ``receive_response`` returns an async generator, which
                # always has ``aclose``; guard anyway for duck-typed test
                # doubles that implement the iterator protocol without it.
                aclose = getattr(message_stream, _ACLOSE_ATTR, None)
                if aclose is not None:
                    await aclose()

        except asyncio.CancelledError:
            # CancelledError is a BaseException, so a watchdog-cancelled turn
            # skips the boundary below. Evict the wedged client (no crash
            # mark) so the next turn rebuilds a fresh one and replays history
            # instead of reusing it and re-tripping the watchdog (#2109).
            self._evict_client_on_cancel(session_key, expected_client=client)
            raise
        except Exception as exc:  # noqa: BLE001 — top-level executor error boundary; records crash and surfaces to caller
            self._pending_framework_context.pop(session_key, None)
            if (
                client_state is not None
                and client_state.safety_check_failure is not None
                and self._clients.get(session_key) is not client_state
            ):
                # The stream broke because the stopped query's session was closed.
                logger.warning("Claude SDK stream ended after a safety-check stop: %s", exc)
                yield _safety_check_error(
                    client_state.safety_check_failure,
                    turn_usage
                    if turn_usage is not None
                    else _usage_from_observed_call(last_call_usage, observed_model or model),
                    runtime_connection,
                )
                return
            if client_state is not None and self._clients.get(session_key) is client_state:
                self._crashed_sessions[session_key] = str(exc)
            await self._close_live_client(session_key, expected_client=client)
            stderr_text = "\n".join(stderr_lines) if stderr_lines else "(no stderr captured)"
            diagnostics_text = (
                "\n".join(system_diagnostics)
                if system_diagnostics
                else "(no system diagnostics captured)"
            )
            logger.error(
                "ClaudeSDKExecutor error: %s\nCLI stderr:\n%s\nCLI system diagnostics:\n%s",
                exc,
                stderr_text,
                diagnostics_text,
            )
            if compaction_occurred:
                compaction_event = _build_compaction_complete_event()
                if compaction_event is not None:
                    yield compaction_event
            yield ExecutorError(
                message=(
                    f"Claude SDK error: {exc}\n"
                    f"CLI stderr:\n{stderr_text}\n"
                    f"CLI system diagnostics:\n{diagnostics_text}"
                ),
                usage=turn_usage
                if turn_usage is not None
                else _usage_from_observed_call(last_call_usage, observed_model or model),
                runtime_connection=runtime_connection,
                preserve_session=self._has_replacement_client(session_key, client),
            )
            return
        finally:
            self._pending_framework_context.pop(session_key, None)
        # A turn can end without ``ResultMessage`` usage — the CLI can close
        # the stream early, fail terminally (auth failure, rejected retries),
        # or be cut short before its final usage is reported. In all of those
        # cases ``turn_usage`` is None and the context-occupancy meter would
        # freeze at the previous successful turn's value, hiding real window
        # fill exactly when a session is in trouble. The latest call's usage
        # was already observed (``last_call_usage``), so synthesize a usage
        # dict from it — for the failure return below AND the completion
        # path — and let the terminal event carry it. Billing
        # ``output_tokens`` reports 0 on an incomplete turn rather than
        # guess. The full ``ResultMessage`` path above still wins whenever
        # it runs.
        if turn_usage is None:
            turn_usage = _usage_from_observed_call(last_call_usage, observed_model or model)
        if client_state is not None and (turn_usage is not None or compaction_occurred):
            # Compaction makes an older reading stale.
            client_state.last_context_tokens = (
                turn_usage.get("context_tokens") if turn_usage is not None else None
            )

        if client_state is not None and client_state.interrupted:
            # The CLI's result for an interrupted query is not a turn outcome. Its compaction
            # never reaches the server, so drop the compacted client and replay history next turn.
            if compaction_occurred:
                self._evict_client_on_cancel(session_key, expected_client=client)
            yield TurnCancelled(usage=turn_usage, runtime_connection=runtime_connection)
            return

        if (
            client_state is not None
            and client_state.safety_check_failure is not None
            and not terminal_auth_failure
        ):
            if compaction_occurred:
                self._evict_client_on_cancel(session_key, expected_client=client)
            yield _safety_check_error(
                client_state.safety_check_failure, turn_usage, runtime_connection
            )
            return

        if terminal_error:
            if compaction_occurred:
                compaction_event = _build_compaction_complete_event()
                if compaction_event is not None:
                    yield compaction_event
            if terminal_auth_failure:
                yield ExecutorError(
                    message=terminal_error,
                    usage=turn_usage,
                    code=CLAUDE_AUTH_FAILED_CODE,
                    title=CLAUDE_AUTH_FAILED_TITLE,
                    remediation=auth_remediation,
                    runtime_connection=runtime_connection,
                    preserve_session=self._has_replacement_client(session_key, client),
                )
            else:
                yield ExecutorError(
                    message=terminal_error,
                    usage=turn_usage,
                    runtime_connection=runtime_connection,
                    preserve_session=self._has_replacement_client(session_key, client),
                )
            return

        # ── LLM_RESPONSE policy evaluation ───────────────────────
        # Evaluate after the stream completes but before TurnComplete
        # so a DENY prevents the response from being persisted.
        if _policy_eval is not None:
            _resp_data: _JsonObject = {
                "model": model,
                "text_preview": (response_text[:500] if response_text else ""),
                "tool_calls_count": len(pending_tools),
            }
            if turn_usage is not None:
                _resp_data["usage"] = turn_usage
            _resp_verdict = await _policy_eval("PHASE_LLM_RESPONSE", _resp_data)
            if _resp_verdict.action == "POLICY_ACTION_DENY":
                _deny_reason = _resp_verdict.reason or "no reason given"
                if compaction_occurred:
                    compaction_event = _build_compaction_complete_event()
                    if compaction_event is not None:
                        yield compaction_event
                yield ExecutorError(
                    message=f"LLM response denied by policy: {_deny_reason}",
                    usage=turn_usage,
                    runtime_connection=runtime_connection,
                    preserve_session=self._has_replacement_client(session_key, client),
                )
                return

        _notify_usage_from_dict(model=model, usage=turn_usage)

        if compaction_occurred:
            compaction_event = _build_compaction_complete_event()
            if compaction_event is not None:
                yield compaction_event

        logger.info("ClaudeSDKExecutor: turn complete")
        yield TurnComplete(
            response=response_text,
            usage=turn_usage,
            runtime_connection=runtime_connection,
            framework_context_injected=framework_context.injected or None,
            framework_context_ids=list(framework_context.attempt_ids)
            if framework_context.injected
            else None,
        )

    async def _spec_or_default_model(self) -> str | None:
        """
        Return the spec model, or the workspace default for an unpinned
        Databricks-profile session, resolved once per executor.

        :returns: The model id, or ``None`` to let the SDK pick its default.
        """
        if self._model_override is None and self._gateway_uses_databricks_profile:
            if self._resolved_default_model is None:
                self._resolved_default_model = await run_sync_on_thread(
                    _resolve_databricks_claude_model, self._databricks_profile
                )
            return self._resolved_default_model
        return self._model_override

    async def _replay_budget(self, messages: list[Message], cfg: ExecutorConfig) -> int | None:
        """
        Size the history a newly launched client replays in its first prompt.

        Prior history is replayed within a share of the turn model's context
        window, so a long session still fits after its client restarts.

        :param messages: Conversation history as inner :class:`Message` dicts.
        :param cfg: The turn's executor config, carrying any model override.
        :returns: Estimated replay tokens allowed, or ``None`` with no prior history.
        """
        if not _has_replayable_history(messages):
            return None
        return int(await self._turn_context_window(cfg) * _REPLAYED_HISTORY_WINDOW_SHARE)

    async def _turn_context_window(self, cfg: ExecutorConfig) -> int:
        """
        Resolve the context window of the model this turn runs on.

        :param cfg: The turn's executor config, carrying any model override.
        :returns: The window in tokens.
        """
        base_model = self._model_override if cfg.model else await self._spec_or_default_model()
        # Off-loop: the window lookup may fetch the model catalog.
        return await run_sync_on_thread(
            _resolve_replay_context_window,
            self._context_window,
            base_model,
            cfg.model,
        )

    async def _deliver_large_text_uploads(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        cfg: ExecutorConfig,
        *,
        latest_only: bool = False,
    ) -> list[Message]:
        """
        Move text uploads too large to inline into the session workspace.

        The agent reads them with ``sys_os_read``, rooted at this executor's
        working directory. Uploads stay inline when the agent lacks that tool,
        when there is no absolute working directory it is sure to reach, in a
        copy-on-write workspace, whose overlay hides later host writes, and
        when the sandbox masks the hidden uploads folder.

        :param messages: Conversation history as inner :class:`Message` dicts.
        :param tools: The turn's Omnigent tool schemas, e.g. ``[{"name": "sys_os_read"}]``.
        :param cfg: The turn's executor config, carrying any model override.
        :param latest_only: Deliver only the trailing user messages, which are
            all a resumed client is sent.
        :returns: The messages with oversized text uploads replaced by
            reference lines.
        """
        tool_names = {tool.get("name") for tool in tools}
        workspace = pathlib.Path(self._cwd) if self._cwd else None
        sandbox = self._os_env_spec.sandbox if self._os_env_spec is not None else None
        if (
            _SYS_OS_READ_TOOL not in tool_names
            or workspace is None
            or not workspace.is_absolute()
            or (sandbox is not None and any(p.copy_on_write for p in sandbox.write_path_specs))
            or sandbox_hides_workspace_entry(self._os_env_spec, WORKSPACE_ATTACHMENT_DIR.parts[0])
        ):
            return messages
        start = 0
        if latest_only:
            # The trailing user run a resumed client is sent; tool items don't end it.
            start = next(
                (
                    len(messages) - index
                    for index, msg in enumerate(reversed(messages))
                    if msg.get("role") not in ("user", "tool_call", "tool_result")
                ),
                0,
            )
        pending = messages[start:]
        if not any(
            _is_text_upload(block)
            for message in pending
            if message.get("role") == "user" and isinstance(message.get("content"), list)
            for block in message["content"]
        ) or not self._omnigent_tools_reachable(tools):
            return messages
        budget = _text_upload_budget_bytes(await self._turn_context_window(cfg))
        readers = _UploadReaders(workspace, has_shell=_SYS_OS_SHELL_TOOL in tool_names)
        delivered = await run_sync_on_thread(_deliver_text_uploads, pending, budget, readers)
        return [*messages[:start], *delivered]

    def _omnigent_tools_reachable(self, tools: list[ToolSpec]) -> bool:
        """
        Whether a new client's CLI can call the turn's Omnigent tools.

        :param tools: The turn's Omnigent tool schemas.
        :returns: False when there are none, or when an enterprise MCP config
            blocks them and no managed relay entry stands in.
        """
        from omnigent.harnesses.claude_native.bridge import managed_mcp_relay_configured
        from omnigent.onboarding.ambient import claude_code_managed_mcp_present

        if not tools:
            return False
        if claude_code_managed_mcp_present():
            return managed_mcp_relay_configured() and self._tool_executor is not None
        return True

    @staticmethod
    def _build_prompt(
        messages: list[Message],
        *,
        resume_session: bool,
        history_token_budget: int | None = None,
        after_interrupt: bool = False,
    ) -> str | list[_JsonObject]:
        """
        Build the prompt for the SDK.

        For continued Claude SDK sessions, send only the latest user
        message. For a fresh session that already has replayable
        history (for example a sub-agent with
        ``pass_history=True``), serialize that history into the
        first prompt so Claude sees the prior conversation context.

        When the latest user message contains multimodal content
        (images, files), returns a list of Anthropic API content
        blocks instead of a plain string so the caller can send
        them through the SDK's structured message path.

        :param messages: Conversation history as inner
            :class:`Message` dicts.
        :param resume_session: ``True`` when the SDK session
            already has prior turns cached (no need to replay
            history).
        :param history_token_budget: Estimated tokens the replayed
            history may use, e.g. ``100000``. The newest prior messages
            that fit are kept behind a marker counting the omitted ones;
            ``None`` replays every prior message.
        :param after_interrupt: ``True`` when the resumed session's
            interruption marker has not been delivered yet.
        :returns: A plain string prompt, or a list of Anthropic
            API content block dicts when multimodal blocks are
            present in the latest user message.
        """
        if resume_session:
            # The live session already holds its tool items; only a fresh one replays them.
            return ClaudeSDKExecutor._extract_trailing_user_content(
                without_tool_history(messages), after_interrupt=after_interrupt
            )

        if not _has_replayable_history(messages):
            return ClaudeSDKExecutor._extract_latest_user_content(messages)

        # Check if the latest user message is multimodal — if so,
        # serialize prior history as a text prefix but preserve the
        # latest message's content blocks for native multimodal
        # delivery to the Anthropic API.
        latest_content = ClaudeSDKExecutor._extract_latest_user_content(messages)
        latest_index = max(i for i, msg in enumerate(messages) if msg.get("role") == "user")
        prior = messages[:latest_index] + messages[latest_index + 1 :]

        omitted = _replay_omitted_count(prior, history_token_budget)
        kept = [_render_prior_message(msg) for msg in prior[omitted:]]

        prior_blocks: list[_JsonObject] = [_text_block("Conversation so far:")]
        if omitted:
            logger.info(
                "ClaudeSDKExecutor: replaying %d of %d prior messages within %d tokens",
                len(kept),
                len(prior),
                history_token_budget,
            )
            prior_blocks.append(
                _text_block(
                    f"[Earlier messages omitted to fit the model's context window: {omitted}.]"
                )
            )
        for rendered in kept:
            prior_blocks.extend(rendered)
        prior_blocks.append(_text_block(""))
        prior_blocks.append(
            _text_block(
                "Respond to the latest user message, using the conversation above as context."
            )
        )
        prior_blocks = _coalesce_text_blocks(prior_blocks)

        if isinstance(latest_content, list):
            return [*prior_blocks, *latest_content]
        # Coalescing leaves an all-text history as the single opening block, so
        # more than one block means an attachment survived and the prompt has
        # to stay structured for its bytes to reach the model.
        if len(prior_blocks) > 1:
            return [*prior_blocks, _text_block(f"\nuser: {latest_content}")]
        return f"{prior_blocks[0]['text']}\n\nuser: {latest_content}"

    @staticmethod
    def _extract_latest_user_content(
        messages: list[Message],
    ) -> str | list[_JsonObject]:
        """
        Extract the latest user message content for the SDK.

        Returns a plain string for text-only messages. When the
        message carries multimodal content blocks (``input_image``,
        ``input_file``), converts them to Anthropic API content
        block format and returns the list so the caller can send
        a structured message through the SDK transport.

        :param messages: Conversation history.
        :returns: A string prompt, or a list of Anthropic content
            block dicts.
        """
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content")
                if content is None:
                    return ""
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    return _to_anthropic_content_blocks(content)
                return str(content)
        return ""

    @staticmethod
    def _extract_trailing_user_content(
        messages: list[Message],
        *,
        after_interrupt: bool = False,
    ) -> str | list[_JsonObject]:
        """
        Extract the trailing run of consecutive user messages for the SDK.

        On a resumed SDK session the client already has all prior turns
        cached, so only the *new* user input is sent. Normally that is a
        single user message, but when the runner batches several buffered
        steered messages into one continuation turn (see
        ``_check_and_start_next_turn``), the tail of history holds more than
        one brand-new user message the SDK has never seen. Sending only the
        last (as :meth:`_extract_latest_user_content` does) silently drops
        the earlier ones. This collects every user message after the last
        non-user (assistant / tool) message and concatenates them so all
        newly-buffered input reaches the model.

        Text messages are joined with blank lines. If any message in the
        trailing run carries multimodal content blocks, the whole run is
        returned as a single list of Anthropic content blocks so the bytes
        survive.

        :param messages: Conversation history.
        :param after_interrupt: ``True`` when an interruption marker in
            the run has not been delivered yet, so it is sent too.
        :returns: A string prompt, or a list of Anthropic content
            block dicts when the trailing run is multimodal.
        """
        trailing: list[Message] = []
        for msg in reversed(messages):
            if msg.get("role") == "user":
                if _is_compact_message(msg):
                    # The runner dispatches earlier input before a compact control.
                    # Compaction may emit no assistant text; keep it out of later prompts.
                    if not trailing:
                        return "/compact"
                    break
                # The live session already received the user input before an interruption.
                if is_interruption_marker(msg):
                    if after_interrupt:
                        trailing.append(msg)
                    break
                trailing.append(msg)
            else:
                break
        trailing.reverse()
        if not trailing:
            return ""
        if len(trailing) == 1:
            return ClaudeSDKExecutor._extract_latest_user_content(trailing)

        # Convert each trailing user message to Anthropic content blocks.
        # If any block is non-text (image/document), keep the structured
        # list so the bytes reach the model; otherwise join the text.
        block_runs: list[list[_JsonObject]] = []
        has_non_text = False
        for msg in trailing:
            content = msg.get("content")
            if content is None:
                block_runs.append([])
            elif isinstance(content, str):
                block_runs.append([_text_block(content)])
            elif isinstance(content, list):
                converted = _to_anthropic_content_blocks(content)
                block_runs.append(converted)
                if any(b.get("type") != "text" for b in converted):
                    has_non_text = True
            else:
                block_runs.append([_text_block(str(content))])

        if has_non_text:
            merged: list[_JsonObject] = []
            for run in block_runs:
                merged.extend(run)
            return merged

        texts: list[str] = []
        for run in block_runs:
            for block in run:
                text = block.get("text")
                if block.get("type") == "text" and isinstance(text, str) and text:
                    texts.append(text)
        return "\n\n".join(texts)


def _current_turn_framework_context(messages: list[dict[str, Any]]) -> _FrameworkContextReceipt:
    """Framework context for this turn: only the trailing user messages' notices.

    Earlier turns' notices, such as who sent them, would misattribute this turn,
    so a fresh session replaying history uses the same window as a resumed one.
    """
    turn: list[dict[str, Any]] = []
    for message in reversed(without_tool_history(messages)):
        # The prompt stops at a /compact control too, so its notices stay with it.
        if message.get("role") != "user" or _is_compact_message(message):
            break
        turn.insert(0, message)
        if is_interruption_marker(message):
            break
    return _FrameworkContextReceipt(
        "\n\n".join(
            notice for message in turn for notice in framework_notices(message.get("content"))
        ),
        tuple(
            attempt_id
            for message in turn
            for attempt_id in framework_context_ids(message.get("content"))
        ),
    )


def _is_compact_message(message: Message) -> bool:
    """Whether a user message is the bare ``/compact`` control, which ends a prompt window."""
    content = message.get("content")
    return content == "/compact" or (
        isinstance(content, list)
        and len(content) == 1
        and isinstance(content[0], dict)
        and content[0].get("type") in {"text", "input_text"}
        and content[0].get("text") == "/compact"
    )
