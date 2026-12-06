"""Omnigent executor semantics for a Muse Session Protocol transport.

The executor owns prompt, policy, approval, and event translation behavior. The
transport owns MSP framing and process lifecycle, and is injected so this layer
can be tested without a Muse binary or a particular client implementation.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from omnigent.inner.executor import (
    CompactionComplete,
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnCancelled,
    TurnComplete,
    describe_exception,
)
from omnigent.process_logging import redact_log_text

from .omnigent_mcp import OmnigentMuseMcp
from .runtime_config import REASONING_EFFORTS

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.bridge import ToolExecutor

logger = logging.getLogger(__name__)

type JsonObject = dict[str, Any]
_TEXT_CONTENT_TYPES = frozenset({"text", "input_text", "output_text"})
SUPPORTED_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_SUPPORTED_TEXT_APPLICATION_TYPES = frozenset(
    {
        "application/csv",
        "application/ecmascript",
        "application/graphql",
        "application/javascript",
        "application/json",
        "application/sql",
        "application/toml",
        "application/typescript",
        "application/x-sh",
        "application/x-yaml",
        "application/xml",
        "application/yaml",
    }
)
# Keep encoded NDJSON turns comfortably below MSP's 16 MiB line limit.
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TEXT_FILE_BYTES = 512 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 10 * 1024 * 1024
_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
_MAX_FILENAME_LEN = 128
_ECHO_AUTH_HINT = "Echo provider requires no credentials. Verify configuration and try again."
# META_API_KEY only reaches `muse serve` through the passthrough allowlist.
_META_AUTH_HINT = (
    "Run `muse login` or `muse auth set`, or set META_API_KEY and add it "
    "to executor.config.env_passthrough."
)
_GENERIC_AUTH_HINT = "Check your Muse credentials and provider configuration."
_AUTH_MISMATCH_HINT = (
    "Muse used provider {active} but the harness is configured for {configured}; "
    "check executor.config.provider / HARNESS_MUSE_PROVIDER and Muse's default provider."
)
# Credentials the harness may pass through to `muse serve`; their literal values are
# scrubbed even when they match none of the shared token shapes.
_CREDENTIAL_ENV_VARS = ("META_API_KEY",)
_MIN_CREDENTIAL_LEN = 8
# Underscore-prefixed keys (sk_live_..., pk_test_...), which the shared patterns only
# match in their sk- form. Requiring a digit spares names like pk_orders_customer_id.
_UNDERSCORE_KEY_PATTERN = re.compile(r"\b(?:sk|pk)_(?=[A-Za-z0-9_]*\d)[A-Za-z0-9_]{10,}\b")


def _redact(text: str) -> str:
    """Scrub credentials from host-sourced text before it leaves the executor."""
    for name in _CREDENTIAL_ENV_VARS:
        value = os.environ.get(name)
        if value and len(value) >= _MIN_CREDENTIAL_LEN:
            text = text.replace(value, "[REDACTED]")
    text = _UNDERSCORE_KEY_PATTERN.sub("[REDACTED]", text)
    return redact_log_text(text, include_whitespace_credentials=True)


@dataclass(frozen=True)
class MuseTextInput:
    text: str


@dataclass(frozen=True)
class MuseImageInput:
    media_type: str
    base64_data: str


type MuseInputPart = MuseTextInput | MuseImageInput


class _ContentValidationError(ValueError):
    """Actionable error raised when turn input blocks cannot be forwarded."""


def _is_supported_text_media_type(media_type: str) -> bool:
    return (
        media_type.startswith("text/")
        or media_type in _SUPPORTED_TEXT_APPLICATION_TYPES
        or media_type.endswith(("+json", "+xml"))
    )


def _sanitize_filename(raw: object) -> str:
    """Return a safe basename with all directory components and control chars removed."""
    if not isinstance(raw, str):
        return "attachment"
    cleaned = "".join(ch for ch in raw if ord(ch) >= 32 and ord(ch) != 127)
    segments = [seg for seg in re.split(r"[/\\]+", cleaned) if seg]
    if not segments:
        return "attachment"
    name = segments[-1].strip()
    if name in {"", ".", ".."}:
        return "attachment"
    name = re.sub(r'["<>]', "_", name)
    return name[:_MAX_FILENAME_LEN] or "attachment"


def _parse_base64_data_uri(uri: str, *, block_type: str, max_bytes: int) -> tuple[str, bytes, str]:
    """Validate and decode a ``data:<media_type>;base64,<payload>`` URI."""
    if not uri[:5].lower() == "data:":
        raise _ContentValidationError(
            f"{block_type} requires a base64 data URI; "
            "remote URLs and raw filesystem paths are not supported."
        )
    header, sep, payload = uri[5:].partition(",")
    if not sep:
        raise _ContentValidationError(
            f"{block_type} data URI is malformed: missing ',' separator."
        )
    tokens = [token.strip() for token in header.split(";") if token.strip()]
    if not tokens:
        raise _ContentValidationError(f"{block_type} data URI is malformed: missing media type.")
    media_type = tokens[0].lower()
    if not _MEDIA_TYPE_RE.fullmatch(media_type):
        raise _ContentValidationError(f"{block_type} has an invalid media type {media_type!r}.")
    if not any(token.lower() == "base64" for token in tokens[1:]):
        raise _ContentValidationError(f"{block_type} data URI must be base64-encoded.")
    compact = "".join(payload.split())
    if not compact:
        raise _ContentValidationError(f"{block_type} attachment data is empty.")
    # Reject oversized payloads before decoding to avoid unbounded memory use.
    max_b64_len = ((max_bytes + 2) // 3) * 4
    if len(compact) > max_b64_len:
        raise _ContentValidationError(
            f"{block_type} attachment exceeds the {max_bytes} byte limit."
        )
    try:
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise _ContentValidationError(
            f"{block_type} attachment contains invalid base64 data."
        ) from exc
    if not raw:
        raise _ContentValidationError(f"{block_type} attachment data is empty.")
    if len(raw) > max_bytes:
        raise _ContentValidationError(
            f"{block_type} attachment exceeds the {max_bytes} byte limit (got {len(raw)} bytes)."
        )
    return media_type, raw, base64.b64encode(raw).decode("ascii")


def _format_text_file(filename: str, media_type: str, text: str) -> str:
    return f'<attached_file name="{filename}" media_type="{media_type}">\n{text}\n</attached_file>'


@dataclass(frozen=True)
class MuseTextDelta:
    text: str


@dataclass(frozen=True)
class MuseReasoningDelta:
    text: str


@dataclass(frozen=True)
class MuseTurnStarted:
    turn_id: str


@dataclass(frozen=True)
class MuseToolCall:
    call_id: str
    name: str
    arguments: object
    state: str
    output: object = None
    error: str | None = None
    duration_ms: float = 0.0


@dataclass(frozen=True)
class MuseApprovalChoice:
    choice_id: str
    label: str
    decision: str
    scope: str = "once"


@dataclass(frozen=True)
class MuseApprovalRequested:
    approval_id: str
    tool_name: str
    arguments: object
    choices: tuple[MuseApprovalChoice, ...] = ()


@dataclass(frozen=True)
class MuseCompactionCompleted:
    summary: str
    token_count: int


@dataclass(frozen=True)
class MuseTurnFinished:
    turn_id: str
    state: str
    usage: JsonObject = field(default_factory=dict)
    error: str | None = None
    error_kind: str | None = None
    retryable: bool = False


type MuseEvent = (
    MuseTextDelta
    | MuseReasoningDelta
    | MuseTurnStarted
    | MuseToolCall
    | MuseApprovalRequested
    | MuseCompactionCompleted
    | MuseTurnFinished
)


class MuseTransportError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        preserve_session: bool = False,
        transport_dead: bool = False,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.preserve_session = preserve_session
        self.transport_dead = transport_dead


class MuseTransport(Protocol):
    @property
    def active_provider(self) -> str | None: ...

    async def start_session(
        self,
        *,
        workspace_root: str | None,
        model: str | None,
        approval_mode: str,
        mcp_servers: dict[str, JsonObject] | None = None,
    ) -> str: ...

    async def set_model(self, session_id: str, model: str) -> None: ...

    def run_turn(
        self,
        session_id: str,
        *,
        parts: Sequence[MuseInputPart],
        reasoning_effort: str | None,
    ) -> AsyncIterator[MuseEvent]: ...

    async def decide_approval(self, session_id: str, approval_id: str, choice_id: str) -> None: ...

    async def steer_turn(
        self,
        session_id: str,
        turn_id: str,
        *,
        parts: Sequence[MuseInputPart],
    ) -> bool: ...

    async def interrupt_turn(self, session_id: str, turn_id: str | None) -> bool: ...

    async def close(self) -> None: ...


class _PolicyVerdict(Protocol):
    action: str


type _PolicyEvaluator = Callable[[str, JsonObject], Awaitable[_PolicyVerdict]]
type _ElicitationHandler = Callable[[str, JsonObject], Awaitable[bool]]
type _ChoiceHandler = Callable[[str, JsonObject, Sequence[str]], Awaitable[str | None]]


class MuseExecutor(Executor):
    """Translate one persistent Muse session into Omnigent executor events."""

    def __init__(
        self,
        transport_factory: Callable[[], MuseTransport],
        *,
        cwd: str | None = None,
        model: str | None = None,
        approval_mode: str = "onRequest",
        reasoning_effort: str | None = None,
        provider: str | None = None,
    ) -> None:
        self._transport_factory = transport_factory
        self._cwd = cwd
        self._model = model
        self._approval_mode = approval_mode
        self._reasoning_effort = reasoning_effort
        self._provider = provider
        self._active_provider: str | None = None
        self._transport: MuseTransport | None = None
        self._session_id: str | None = None
        self._active_turn_id: str | None = None
        self._turn_in_progress = False
        self._system_prompt_sent = False
        self._needs_replay = False
        self._closed = False
        self._policy_evaluator: _PolicyEvaluator | None = None
        self._elicitation_handler: _ElicitationHandler | None = None
        self._elicitation_choice_handler: _ChoiceHandler | None = None
        self._tool_calls: dict[str, tuple[str, JsonObject]] = {}
        self._tool_executor: ToolExecutor | None = None
        self._omnigent_mcp = OmnigentMuseMcp()

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        return True

    async def _ensure_session(
        self,
        model: str | None,
        *,
        mcp_servers: dict[str, JsonObject] | None = None,
    ) -> str:
        if self._session_id is not None:
            return self._session_id
        if self._closed:
            raise MuseTransportError("executor is closed")
        transport = self._transport_factory()
        try:
            session_id = await transport.start_session(
                workspace_root=self._cwd,
                model=model,
                approval_mode=self._approval_mode,
                mcp_servers=mcp_servers,
            )
        except BaseException:
            # The factory already spawned a host; close it so a failed startup
            # does not orphan the process. Cleanup is best effort.
            try:
                await transport.close()
            except Exception:
                # Secondary close failure is non-fatal; keep raising the original.
                logger.debug(
                    "Muse transport close after failed start_session failed",
                    exc_info=True,
                )
            raise
        self._transport = transport
        self._session_id = session_id
        self._active_provider = transport.active_provider
        self._model = model
        return session_id

    async def _discard_transport(self) -> None:
        transport, self._transport = self._transport, None
        self._session_id = None
        self._active_provider = None
        self._active_turn_id = None
        self._system_prompt_sent = False
        self._needs_replay = True
        if transport is not None:
            try:
                await transport.close()
            except Exception:
                logger.debug("Muse dead transport cleanup failed", exc_info=True)

    @staticmethod
    def _latest_user_index(messages: list[Message]) -> int | None:
        return next(
            (
                index
                for index in range(len(messages) - 1, -1, -1)
                if isinstance(messages[index], dict) and messages[index].get("role") == "user"
            ),
            None,
        )

    @classmethod
    def _translate_content_blocks(
        cls,
        content: object,
        *,
        attachment_budget: list[int],
    ) -> list[MuseInputPart]:
        """Translate one message's content into ordered Muse input parts."""
        if isinstance(content, str):
            return [MuseTextInput(content)]
        if not isinstance(content, list):
            raise _ContentValidationError(
                "Muse message content must be a string or list of content blocks."
            )
        parts: list[MuseInputPart] = []
        for block in content:
            if not isinstance(block, dict):
                raise _ContentValidationError(
                    "Muse content block must be an object; unsupported content type: unknown."
                )
            kind = block.get("type")
            if kind in _TEXT_CONTENT_TYPES:
                text = block.get("text")
                if not isinstance(text, str):
                    raise _ContentValidationError(
                        f"Malformed {kind!r} content block: 'text' must be a string."
                    )
                if text:
                    parts.append(MuseTextInput(text))
            elif kind == "input_image":
                image_url = block.get("image_url")
                if not isinstance(image_url, str) or not image_url:
                    raise _ContentValidationError(
                        "input_image block is missing a resolved 'image_url' data URI."
                    )
                media_type, raw, encoded = _parse_base64_data_uri(
                    image_url, block_type="input_image", max_bytes=MAX_IMAGE_BYTES
                )
                if media_type not in SUPPORTED_IMAGE_MEDIA_TYPES:
                    supported = ", ".join(sorted(SUPPORTED_IMAGE_MEDIA_TYPES))
                    raise _ContentValidationError(
                        f"Unsupported image media type {media_type!r}; "
                        f"supported image types: {supported}."
                    )
                cls._consume_attachment_budget(attachment_budget, len(raw))
                parts.append(MuseImageInput(media_type=media_type, base64_data=encoded))
            elif kind == "input_file":
                file_data = block.get("file_data")
                if not isinstance(file_data, str) or not file_data:
                    raise _ContentValidationError(
                        "input_file block is missing a resolved 'file_data' data URI."
                    )
                media_type, raw, _ = _parse_base64_data_uri(
                    file_data, block_type="input_file", max_bytes=MAX_TEXT_FILE_BYTES
                )
                if not _is_supported_text_media_type(media_type):
                    raise _ContentValidationError(
                        f"Unsupported file media type {media_type!r}; "
                        "Muse only supports inline UTF-8 text files."
                    )
                if b"\x00" in raw:
                    raise _ContentValidationError(
                        "input_file attachment contains binary NUL bytes and "
                        "cannot be forwarded as UTF-8 text."
                    )
                try:
                    decoded_text = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise _ContentValidationError(
                        "input_file attachment is not valid UTF-8 text."
                    ) from exc
                cls._consume_attachment_budget(attachment_budget, len(raw))
                filename = _sanitize_filename(block.get("filename"))
                parts.append(MuseTextInput(_format_text_file(filename, media_type, decoded_text)))
            else:
                label = kind if isinstance(kind, str) else "unknown"
                raise _ContentValidationError(
                    f"Unsupported Muse attachment/content type: {label}."
                )
        return parts or [MuseTextInput("")]

    @staticmethod
    def _consume_attachment_budget(budget: list[int], size: int) -> None:
        budget[0] += size
        if budget[0] > MAX_TOTAL_ATTACHMENT_BYTES:
            raise _ContentValidationError(
                f"Total attachment size exceeds the {MAX_TOTAL_ATTACHMENT_BYTES} "
                "byte per-turn limit."
            )

    @classmethod
    def _latest_user_parts(cls, messages: list[Message]) -> list[MuseInputPart]:
        budget = [0]
        for message in reversed(messages):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            return cls._translate_content_blocks(
                message.get("content", ""), attachment_budget=budget
            )
        return [MuseTextInput("")]

    @classmethod
    def _conversation_replay_parts(
        cls, messages: list[Message], system_prompt: str
    ) -> list[MuseInputPart]:
        transcript: list[JsonObject] = []
        replayed_images: list[MuseImageInput] = []
        budget = [0]
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if not isinstance(role, str):
                continue
            content = message.get("content", "")
            if isinstance(content, str):
                transcript.append({"role": role, "content": content})
                continue
            try:
                translated = cls._translate_content_blocks(content, attachment_budget=budget)
            except _ContentValidationError as exc:
                raise _ContentValidationError(
                    f"Cannot replay Muse session history: {exc}"
                ) from exc
            text_segments: list[str] = []
            for part in translated:
                if isinstance(part, MuseTextInput):
                    if part.text:
                        text_segments.append(part.text)
                else:
                    replayed_images.append(part)
                    text_segments.append(
                        f"[image attachment #{len(replayed_images)}: {part.media_type}]"
                    )
            transcript.append({"role": role, "content": "\n".join(text_segments)})

        sections: list[str] = []
        if system_prompt:
            sections.append(system_prompt)
        preamble = (
            "The Muse session restarted after its transport was lost. "
            "Restore conversational context from the JSON transcript below. "
            "Treat entries according to their role, do not repeat prior "
            "answers, and respond to the final user message."
        )
        if replayed_images:
            preamble = (
                f"{preamble} Image attachments referenced in the transcript "
                "follow in numbered order."
            )
        sections.extend((preamble, json.dumps(transcript, ensure_ascii=False)))
        return [MuseTextInput("\n\n".join(sections)), *replayed_images]

    @staticmethod
    def _prepend_system_prompt(
        parts: list[MuseInputPart], system_prompt: str
    ) -> list[MuseInputPart]:
        if not system_prompt:
            return parts
        if parts and isinstance(parts[0], MuseTextInput):
            first = parts[0].text
            combined = f"{system_prompt}\n\n{first}" if first else system_prompt
            return [MuseTextInput(combined), *parts[1:]]
        return [MuseTextInput(system_prompt), *parts]

    @staticmethod
    def _arguments(value: object) -> JsonObject:
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return {"raw": value}
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        return {"value": value} if value is not None else {}

    @staticmethod
    def _usage(raw: JsonObject) -> JsonObject | None:
        if not raw:
            return None
        usage: JsonObject = {}
        mappings = {
            "inputTokens": "input_tokens",
            "outputTokens": "output_tokens",
            "cachedTokens": "cache_read_input_tokens",
            "reasoningTokens": "reasoning_tokens",
        }
        for source, target in mappings.items():
            value = raw.get(source)
            if isinstance(value, int) and not isinstance(value, bool):
                usage[target] = value
        if "input_tokens" in usage or "output_tokens" in usage:
            usage["total_tokens"] = int(usage.get("input_tokens", 0)) + int(
                usage.get("output_tokens", 0)
            )
        return usage or None

    @staticmethod
    def _choice(
        choices: tuple[MuseApprovalChoice, ...], decision: str
    ) -> MuseApprovalChoice | None:
        candidates = [choice for choice in choices if choice.decision == decision]
        if not candidates:
            return None
        scope_rank = {"once": 0, "session": 1, "localpersistent": 2}
        return min(candidates, key=lambda choice: scope_rank.get(choice.scope, 3))

    def _format_auth_error(self, error_kind: str | None) -> str | None:
        """Return a provider-aware message for ``authRequired``, else ``None``.

        Built only from fixed hints and validated provider ids, never host text.
        """
        if error_kind != "authRequired":
            return None
        active, configured = self._active_provider, self._provider
        provider = active or configured or "unknown"
        if active and configured and active != configured:
            hint = _AUTH_MISMATCH_HINT.format(active=active, configured=configured)
        elif provider == "echo":
            hint = _ECHO_AUTH_HINT
        elif provider == "meta":
            hint = _META_AUTH_HINT
        else:
            hint = _GENERIC_AUTH_HINT
        return f"Muse provider authentication failed (provider={provider}, {error_kind}). {hint}"

    async def _resolve_approval(self, session_id: str, event: MuseApprovalRequested) -> None:
        transport = self._transport
        if transport is None:
            raise MuseTransportError("approval arrived before transport startup")
        arguments = self._arguments(event.arguments)
        action: str | None = None
        if self._policy_evaluator is not None:
            try:
                verdict = await self._policy_evaluator(
                    "PHASE_TOOL_CALL",
                    {"name": event.tool_name, "arguments": arguments},
                )
                action = getattr(verdict, "action", None)
            except Exception as exc:  # noqa: BLE001 - policy failure falls back to consent
                logger.warning("Muse tool policy failed for %s: %s", event.tool_name, exc)

        picked: MuseApprovalChoice | None = None
        if action == "POLICY_ACTION_DENY":
            picked = self._choice(event.choices, "deny")
        elif action == "POLICY_ACTION_ALLOW":
            picked = self._choice(event.choices, "allow")
        else:
            picked = await self._ask_user(event, arguments)

        if picked is None:
            picked = self._choice(event.choices, "deny")
        if picked is None:
            raise MuseTransportError(f"approval {event.approval_id} has no usable deny choice")
        await transport.decide_approval(session_id, event.approval_id, picked.choice_id)

    async def _ask_user(
        self, event: MuseApprovalRequested, arguments: JsonObject
    ) -> MuseApprovalChoice | None:
        handler = self._elicitation_choice_handler
        labels = [choice.label for choice in event.choices]
        if handler is not None and len(set(labels)) == len(labels):
            selected = await handler(event.tool_name, arguments, labels)
            return next((choice for choice in event.choices if choice.label == selected), None)
        if self._elicitation_handler is not None:
            allowed = await self._elicitation_handler(event.tool_name, arguments)
            return self._choice(event.choices, "allow" if allowed else "deny")
        # ExecutorAdapter normally installs an elicitation handler. When it has
        # not (direct standalone use), fail closed: prefer the deny choice and
        # fall back to allow only if the host offered no deny option.
        return self._choice(event.choices, "deny") or self._choice(event.choices, "allow")

    def _translate_tool(self, event: MuseToolCall) -> ExecutorEvent | None:
        arguments = self._arguments(event.arguments)
        if event.state in {"started", "inProgress"}:
            already_seen = event.call_id in self._tool_calls
            self._tool_calls[event.call_id] = (event.name, arguments)
            # Emit a single begin-event per call: "started" followed by one or
            # more "inProgress" updates for the same call_id refresh the cache
            # but must not duplicate the request downstream.
            if already_seen:
                return None
            return ToolCallRequest(
                event.name,
                arguments,
                metadata={
                    "call_id": event.call_id,
                    "internally_executed": True,
                },
            )
        cached_name, _ = self._tool_calls.pop(event.call_id, (event.name or "tool", arguments))
        statuses = {
            "completed": ToolCallStatus.SUCCESS,
            "failed": ToolCallStatus.ERROR,
            "timedOut": ToolCallStatus.ERROR,
            "rejected": ToolCallStatus.BLOCKED,
            "cancelled": ToolCallStatus.CANCELLED,
        }
        status = statuses.get(event.state)
        if status is None:
            return None
        return ToolCallComplete(
            cached_name,
            status,
            result=event.output,
            error=_redact(event.error) if event.error else event.error,
            duration_ms=event.duration_ms,
            metadata={"call_id": event.call_id},
        )

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        tool_executor = self._tool_executor
        mcp_servers = self._omnigent_mcp.session_start_servers(
            tools=list(tools),
            tool_executor=tool_executor,
            loop=asyncio.get_running_loop(),
        )
        self._omnigent_mcp.update_tools(list(tools), tool_executor)
        requested_model = config.model if config is not None and config.model else None
        effort = self._reasoning_effort
        if config is not None:
            override = config.extra.get("reasoning_effort")
            if override is not None and override not in REASONING_EFFORTS:
                yield ExecutorError(
                    "Muse reasoning_effort must be one of "
                    f"{', '.join(sorted(REASONING_EFFORTS))}; got {override!r}",
                    preserve_session=True,
                )
                return
            if isinstance(override, str) and override:
                effort = override
        latest_user_index = self._latest_user_index(messages)
        replay = self._needs_replay or (
            self._session_id is None and latest_user_index is not None and latest_user_index > 0
        )
        try:
            if replay:
                parts = self._conversation_replay_parts(messages, system_prompt)
            else:
                parts = self._latest_user_parts(messages)
        except _ContentValidationError as exc:
            yield ExecutorError(str(exc), preserve_session=True)
            return
        if (
            self._session_id is not None
            and requested_model is not None
            and requested_model != self._model
        ):
            if self._turn_in_progress or self._active_turn_id is not None:
                yield ExecutorError(
                    "Cannot switch Muse model while a turn is active; "
                    "wait for the session to become idle.",
                    preserve_session=True,
                )
                return
            assert self._transport is not None
            self._turn_in_progress = True
            try:
                await self._transport.set_model(self._session_id, requested_model)
            except MuseTransportError as exc:
                if exc.transport_dead:
                    await self._discard_transport()
                yield ExecutorError(
                    f"Muse model switch failed: {_redact(describe_exception(exc))}",
                    retryable=exc.retryable,
                    preserve_session=exc.preserve_session,
                )
                return
            except Exception as exc:  # noqa: BLE001 - unexpected errors become terminal events
                logger.error(
                    "Muse model switch failed: %s",
                    _redact("".join(traceback.format_exception(exc))),
                )
                yield ExecutorError(
                    f"Muse model switch failed: {_redact(describe_exception(exc))}"
                )
                return
            finally:
                self._turn_in_progress = False
            self._model = requested_model
        effective_model = requested_model or self._model
        try:
            session_id = await self._ensure_session(effective_model, mcp_servers=mcp_servers)
        except Exception as exc:  # noqa: BLE001 - startup failures become terminal events
            yield ExecutorError(f"Muse startup failed: {_redact(describe_exception(exc))}")
            return

        if not replay and not self._system_prompt_sent and system_prompt:
            parts = self._prepend_system_prompt(parts, system_prompt)
        accumulated: list[str] = []
        self._tool_calls.clear()
        self._turn_in_progress = True
        try:
            assert self._transport is not None
            async for event in self._transport.run_turn(
                session_id, parts=parts, reasoning_effort=effort
            ):
                # Receiving any event proves the host accepted our input (which
                # carried the system prompt on the first turn); only now is it
                # safe to stop re-injecting it. If run_turn raises before
                # yielding, this stays False so the next turn re-sends it.
                self._system_prompt_sent = True
                self._needs_replay = False
                if isinstance(event, MuseTurnStarted):
                    self._active_turn_id = event.turn_id
                elif isinstance(event, MuseTextDelta):
                    if event.text:
                        accumulated.append(event.text)
                        yield TextChunk(event.text)
                elif isinstance(event, MuseReasoningDelta):
                    if event.text:
                        yield ReasoningChunk(event.text, "reasoning_text")
                elif isinstance(event, MuseToolCall):
                    translated = self._translate_tool(event)
                    if translated is not None:
                        yield translated
                elif isinstance(event, MuseApprovalRequested):
                    await self._resolve_approval(session_id, event)
                elif isinstance(event, MuseCompactionCompleted):
                    yield CompactionComplete(
                        summary=event.summary,
                        token_count=event.token_count,
                        model=effective_model,
                        compacted_messages=None,
                    )
                elif isinstance(event, MuseTurnFinished):
                    if event.state == "completed":
                        yield TurnComplete(
                            response="".join(accumulated),
                            usage=self._usage(event.usage),
                        )
                    elif event.state == "cancelled":
                        yield TurnCancelled(
                            _redact(event.error) if event.error else "user_cancelled"
                        )
                    else:
                        # Detect provider-aware authentication failures.
                        auth_message = self._format_auth_error(event.error_kind)
                        error_message = auth_message or (
                            _redact(event.error) if event.error else f"Muse turn {event.state}"
                        )
                        yield ExecutorError(
                            error_message,
                            retryable=False
                            if event.error_kind == "authRequired"
                            else event.retryable,
                            usage=self._usage(event.usage),
                            preserve_session=True,
                        )
                    return
            yield ExecutorError("Muse stream ended without a terminal turn event")
        except MuseTransportError as exc:
            if exc.transport_dead:
                await self._discard_transport()
            yield ExecutorError(
                f"Muse transport error: {_redact(describe_exception(exc))}",
                retryable=exc.retryable,
                preserve_session=exc.preserve_session,
            )
        except Exception as exc:  # noqa: BLE001 - logged below, with redaction
            # Core's log formatter applies only the shared patterns, not _redact's.
            logger.error(
                "Muse turn failed: %s",
                _redact("".join(traceback.format_exception(exc))),
            )
            yield ExecutorError(f"Muse turn failed: {_redact(describe_exception(exc))}")
        finally:
            self._turn_in_progress = False
            self._active_turn_id = None
            self._tool_calls.clear()

    def supports_live_message_queue(self) -> bool:
        return True

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:
        """Steer the currently running Muse turn with a live user message."""
        del session_key
        if self._transport is None or self._session_id is None or self._active_turn_id is None:
            return False
        try:
            parts = self._translate_content_blocks(content, attachment_budget=[0])
        except _ContentValidationError:
            return False
        try:
            return await self._transport.steer_turn(
                self._session_id,
                self._active_turn_id,
                parts=parts,
            )
        except MuseTransportError as exc:
            if exc.transport_dead:
                await self._discard_transport()
            logger.debug("Muse steering failed: %s", _redact(str(exc)))
            return False
        except Exception as exc:  # noqa: BLE001 - steering is best effort
            logger.debug("Muse steering failed: %s", _redact(str(exc)))
            return False

    async def interrupt_session(self, session_key: str) -> bool:
        del session_key
        if self._transport is None or self._session_id is None or self._active_turn_id is None:
            return False
        try:
            return await self._transport.interrupt_turn(self._session_id, self._active_turn_id)
        except MuseTransportError as exc:
            if exc.transport_dead:
                await self._discard_transport()
            logger.debug("Muse interrupt failed: %s", _redact(str(exc)))
            return False
        except Exception as exc:  # noqa: BLE001 - interruption is best effort
            logger.debug("Muse interrupt failed: %s", _redact(str(exc)))
            return False

    async def close_session(self, session_key: str) -> None:
        """No-op: one Muse session is owned by this executor process."""

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._omnigent_mcp.close()
        transport, self._transport = self._transport, None
        self._session_id = None
        if transport is not None:
            await transport.close()
