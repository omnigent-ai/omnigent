"""Estimate what fills a session's context window, for the web breakdown view.

Every figure here is derived from content size (see
:mod:`omnigent.runtime.context_breakdown`), not from a tokenizer: the
provider-reported total stays the measured value the rows are relative to.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any

from pydantic import ValidationError

from omnigent.entities import ConversationItem
from omnigent.entities.context_breakdown import TurnContextBreakdown
from omnigent.entities.conversation import (
    COMPACTION_SUMMARY_REPLAY_PROMPT,
    CompactionData,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NativeToolData,
    external_item_id,
    is_omitted_binary_payload,
)
from omnigent.entities.file import StoredFile
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.harness_capabilities import InstructionDelivery
from omnigent.inner.native_attachments import (
    TEXT_FILE_ONLY_HARNESSES,
    attachment_is_inlined,
    decode_data_uri,
    inline_file_is_text,
)
from omnigent.llms.errors import (
    APPROX_BYTES_PER_TOKEN,
    CONTEXT_EXCEEDED_CODES,
    is_context_overflow_message,
)
from omnigent.runtime.content_resolver import inline_file_media_type
from omnigent.runtime.context_breakdown import (
    ATTACHMENT_BLOCK_TYPES,
    IMAGE_TOKEN_ESTIMATE,
    TEXT_BLOCK_TYPES,
    data_uri_media_type,
    estimate_attachment_tokens,
    estimate_text_tokens,
    estimate_without_binary,
    inline_payload_bytes,
)
from omnigent.runtime.prompt import compose_delivered_instructions, dedupe_tool_output_images
from omnigent.server.schemas import (
    ContextBreakdownAttachment,
    ContextBreakdownCategory,
    ContextBreakdownFailedAttempt,
    ContextBreakdownMeasured,
    SessionContextBreakdown,
)
from omnigent.spec.types import AgentSpec

# Most recent items read per breakdown, so a very long session stays cheap.
MAX_SCANNED_ITEMS = 2_000

# Provider-shaped binary blocks, e.g. in a native harness's checkpoint messages.
_PROVIDER_BINARY_BLOCK_TYPES = frozenset({"image", "document"})
_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})
# Bookkeeping keys on a retained checkpoint entry that are never sent to the model.
_SNAPSHOT_ENVELOPE_KEYS = frozenset({"id", "forwarded_source_ids", "message_id", "status"})
# Native harnesses whose mirrored transcript and checkpoints follow the replay
# rules the history scan models; the others keep a history it cannot size.
_SIZED_NATIVE_HISTORY_HARNESSES = frozenset({"claude-native"})


def _estimate_tool_output_tokens(output: str) -> int:
    """Estimate a tool result as it is replayed, with stored images reduced to placeholders."""
    return estimate_without_binary(dedupe_tool_output_images(output))


@dataclass
class ToolSources:
    """
    Tool sources declared by a session's agent. Schemas are listed by the
    runner at turn time, so their size is not estimated here.

    :param mcp_servers: Enabled MCP server names, e.g. ``["github"]``.
    :param local_tool_count: Agent-bundled tools, e.g. ``2``.
    :param builtin_tool_count: Configured built-in tools, e.g. ``1``.
    """

    mcp_servers: list[str] = field(default_factory=list)
    local_tool_count: int = 0
    builtin_tool_count: int = 0


@dataclass
class HistoryEstimate:
    """
    Estimated size of a session's live conversation history.

    :param estimated_tokens: Estimated tokens of the live history, including
        the latest compaction summary and excluding attachments.
    :param item_count: Messages and tool calls/results still sent in full.
    :param summarized_item_count: Earlier messages and tool calls/results
        replaced by a compaction summary.
    :param summary_tokens: Estimated size of what replaces the compacted
        history: the checkpoint's retained messages when it has them, else the
        replayed summary and its prompt; ``0`` when never compacted.
    :param partial: The scan stopped at its item cap before the summarized
        range, so the live counts are lower bounds.
    :param summarized_partial: The scan stopped inside the summarized range,
        so ``summarized_item_count`` is a lower bound.
    """

    estimated_tokens: int = 0
    item_count: int = 0
    summarized_item_count: int = 0
    summary_tokens: int = 0
    partial: bool = False
    summarized_partial: bool = False


def summarize_tools(spec: AgentSpec) -> ToolSources:
    """
    List the tool sources the session's agent declares.

    :param spec: The resolved agent spec, with session MCP selections applied.
    :returns: Enabled MCP servers and tool counts.
    """
    return ToolSources(
        mcp_servers=[server.name for server in spec.mcp_servers],
        local_tool_count=len(spec.local_tools),
        builtin_tool_count=len(spec.tools.builtins),
    )


@dataclass
class _AttachmentRef:
    """An attachment block found in the live history, before its file lookup."""

    file_id: str | None
    filename: str | None
    is_image: bool
    inline_bytes: int | None
    # The inline payload when it is a data URI, which a native harness decodes to a file.
    data_uri: str | None = None
    # A compaction snapshot replaced the payload with a marker.
    omitted: bool = False
    # A provider-shaped block a checkpoint replays to the model as-is.
    provider_block: bool = False


@dataclass
class _LiveEntry:
    """One live item's estimate, kept until overlap with a checkpoint is known."""

    item_id: str
    tokens: int
    attachments: list[_AttachmentRef]


@dataclass
class _Checkpoint:
    """What the model receives in place of the compacted history."""

    tokens: int
    attachments: list[_AttachmentRef]
    # Items the checkpoint's retained messages already carry.
    covered_item_ids: set[str]


def _block_payload(block: dict[str, Any]) -> object:
    """The data-URI field a native harness decodes (``image_url`` first)."""
    return block.get("image_url") or block.get("file_data")


def _attachment_ref(block: dict[str, Any]) -> _AttachmentRef:
    """Describe an ``input_image`` / ``input_file`` block."""
    file_id = block.get("file_id")
    filename = block.get("filename")
    payload = _block_payload(block)
    return _AttachmentRef(
        file_id=file_id if isinstance(file_id, str) else None,
        filename=filename if isinstance(filename, str) else None,
        is_image=block.get("type") == "input_image",
        inline_bytes=inline_payload_bytes(block),
        data_uri=payload if isinstance(payload, str) and payload.startswith("data:") else None,
        omitted=is_omitted_binary_payload(payload),
    )


def _provider_block_ref(block: dict[str, Any]) -> _AttachmentRef:
    """Describe a provider-shaped ``image`` / ``document`` block from a checkpoint."""
    source = block.get("source")
    data = source.get("data") if isinstance(source, dict) else None
    return _AttachmentRef(
        file_id=None,
        filename=None,
        is_image=block.get("type") == "image",
        inline_bytes=None,
        omitted=is_omitted_binary_payload(data),
        provider_block=True,
    )


def _snapshot_block_tokens(block: dict[str, Any]) -> tuple[int, _AttachmentRef | None]:
    """Estimate a checkpoint block outside the plain text and attachment types."""
    block_type = block.get("type")
    if block_type in _THINKING_BLOCK_TYPES:
        # Prior-turn thinking does not count toward the input context.
        return 0, None
    if block_type in _PROVIDER_BINARY_BLOCK_TYPES:
        source = block.get("source")
        if isinstance(source, dict) and source.get("type") == "text":
            data = source.get("data")
            return (estimate_text_tokens(data) if isinstance(data, str) else 0), None
        return 0, _provider_block_ref(block)
    # Tool calls and results inside a transcript message.
    return estimate_without_binary(block), None


def _content_tokens(
    content: object, *, snapshot: bool = False
) -> tuple[int, list[_AttachmentRef]]:
    """
    Estimate message content and collect its attachments, in block order.

    Live messages count text and attachment blocks; a checkpoint's retained
    transcript messages also carry tool and provider blocks that it replays.
    """
    if isinstance(content, str):
        return estimate_text_tokens(content), []
    tokens = 0
    attachments: list[_AttachmentRef] = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type in TEXT_BLOCK_TYPES:
            text = block.get("text")
            if isinstance(text, str):
                tokens += estimate_text_tokens(text)
        elif block_type in ATTACHMENT_BLOCK_TYPES:
            attachments.append(_attachment_ref(block))
        elif snapshot:
            block_tokens, ref = _snapshot_block_tokens(block)
            tokens += block_tokens
            if ref is not None:
                attachments.append(ref)
    return tokens, attachments


def _snapshot_entry_tokens(entry: dict[str, Any]) -> tuple[int, list[_AttachmentRef]]:
    """Estimate one retained checkpoint entry: a message, or a tool call/output record."""
    if entry.get("type", "message") == "message" and "content" in entry:
        return _content_tokens(entry["content"], snapshot=True)
    payload = {key: value for key, value in entry.items() if key not in _SNAPSHOT_ENVELOPE_KEYS}
    return estimate_without_binary(payload), []


def _item_tokens(item: ConversationItem) -> tuple[int, list[_AttachmentRef]] | None:
    """
    Estimate one live item, or ``None`` when it is not model context.

    Reasoning is skipped: providers drop or encrypt prior reasoning.
    """
    data = item.data
    if isinstance(data, MessageData):
        return _content_tokens(data.content)
    if isinstance(data, FunctionCallData):
        return estimate_text_tokens(data.name + data.arguments), []
    if isinstance(data, FunctionCallOutputData):
        return _estimate_tool_output_tokens(data.output), []
    if isinstance(data, NativeToolData):
        native_item = data.item
        if native_item.get("type") == "image_generation_call" and "result" in native_item:
            # The generated image is stored as bare base64 under ``result``.
            rest = {key: value for key, value in native_item.items() if key != "result"}
            return estimate_without_binary(rest) + IMAGE_TOKEN_ESTIMATE, []
        return estimate_without_binary(native_item), []
    return None


def _checkpoint(
    data: CompactionData, *, session_id: str | None, native: bool
) -> _Checkpoint | None:
    """
    Size what a compaction replays, or ``None`` when replay ignores it.

    Retained ``compacted_messages`` replace the summary when present. The
    runner's turn replay accepts any compaction; a native harness replays only
    checkpoints with retained messages and skips live items whose
    ``forwarded_source_ids`` they already carry.
    """
    if native and not data.compacted_messages:
        return None
    if not data.compacted_messages:
        # Replay sends a fixed prompt and the summary; ``token_count`` records the
        # whole post-compaction context for some harnesses, so it is not used.
        tokens = estimate_text_tokens(COMPACTION_SUMMARY_REPLAY_PROMPT) + estimate_text_tokens(
            data.summary
        )
        return _Checkpoint(tokens=tokens, attachments=[], covered_item_ids=set())
    tokens = 0
    attachments: list[_AttachmentRef] = []
    covered: set[str] = set()
    for entry in data.compacted_messages:
        if not isinstance(entry, dict):
            continue
        entry_tokens, entry_attachments = _snapshot_entry_tokens(entry)
        tokens += entry_tokens
        attachments.extend(entry_attachments)
        source_ids = entry.get("forwarded_source_ids")
        if native and session_id is not None and isinstance(source_ids, list):
            covered.update(
                external_item_id(session_id, source_id)
                for source_id in source_ids
                if isinstance(source_id, str)
            )
    return _Checkpoint(tokens=tokens, attachments=attachments, covered_item_ids=covered)


def _is_history_content(item: ConversationItem, *, native: bool) -> bool:
    """Whether an item is replayable content a checkpoint can replace."""
    if isinstance(item.data, NativeToolData):
        return native
    return isinstance(item.data, MessageData | FunctionCallData | FunctionCallOutputData)


def scan_history(
    items_newest_first: Iterable[ConversationItem],
    *,
    session_id: str | None = None,
    native: bool = False,
    max_items: int = MAX_SCANNED_ITEMS,
) -> tuple[HistoryEstimate, list[_AttachmentRef]]:
    """
    Estimate the live history from items read newest first.

    Approximates what a fresh replay sends. The runner replays the latest
    compaction in place of every item before it
    (``omnigent/runner/session_history.py``), then messages, tool calls/results
    and error notices; harness adapters drop the error notices and may drop or
    cap some of the rest, so errors are not counted. A
    native harness replays the latest compaction with retained messages
    instead, also keeps provider tool items, and skips later items those
    messages already carry.

    :param items_newest_first: The session's items in descending position.
    :param session_id: The session, used to match a checkpoint's
        ``forwarded_source_ids`` to item ids; ``None`` skips that matching.
    :param native: The session runs a native harness.
    :param max_items: Items to read before marking the result partial.
    :returns: The history estimate and live attachments, oldest first.
    """
    history = HistoryEstimate()
    live: list[_LiveEntry] = []
    checkpoint: _Checkpoint | None = None
    summarized = False
    for scanned, item in enumerate(items_newest_first):
        if scanned >= max_items:
            if summarized:
                history.summarized_partial = True
            else:
                history.partial = True
            break
        if summarized:
            if _is_history_content(item, native=native):
                history.summarized_item_count += 1
            continue
        if isinstance(item.data, CompactionData):
            checkpoint = _checkpoint(item.data, session_id=session_id, native=native)
            # Replay drops every item before its checkpoint.
            summarized = checkpoint is not None
            continue
        if not native and isinstance(item.data, NativeToolData):
            # The runner's turn replay sends only messages and tool calls/results.
            continue
        estimate = _item_tokens(item)
        if estimate is not None:
            live.append(_LiveEntry(item.id, *estimate))
    covered = checkpoint.covered_item_ids if checkpoint is not None else set()
    attachments: list[_AttachmentRef] = []
    if checkpoint is not None:
        history.summary_tokens = checkpoint.tokens
        history.estimated_tokens += checkpoint.tokens
        attachments.extend(checkpoint.attachments)
    for entry in reversed(live):
        if entry.item_id in covered:
            continue
        history.item_count += 1
        history.estimated_tokens += entry.tokens
        attachments.extend(entry.attachments)
    return history, attachments


def _materializes(ref: _AttachmentRef) -> bool:
    """Whether a native harness can write this inline attachment to a file."""
    if ref.data_uri is None or decode_data_uri(ref.data_uri) is None:
        return False
    # The harness refuses a name that resolves to the parent directory.
    return ref.filename is None or PurePath(ref.filename).name != ".."


def resolve_attachment(
    ref: _AttachmentRef,
    lookup_file: Callable[[str], StoredFile | None],
    *,
    native: bool = False,
    text_files_only: bool = False,
) -> ContextBreakdownAttachment:
    """
    Resolve an attachment's size, delivery and token estimate.

    :param ref: The attachment block found in the history.
    :param lookup_file: Returns the session's stored file for an id, or ``None``.
    :param native: The session runs a native harness, which hands each
        attachment it can write to disk to its CLI as a file path.
    :param text_files_only: The harness drops an inline file that is not text
        (e.g. a PDF) before the request, so it is not delivered.
    :returns: The attachment row for the breakdown.
    """
    if ref.file_id is None:
        # Bytes carried inline in the message itself.
        size = ref.inline_bytes
        if ref.omitted:
            # A compaction snapshot dropped the payload, so only a marker remains.
            return ContextBreakdownAttachment(filename=ref.filename, delivery="missing")
        if ref.provider_block:
            # Replayed to the model as-is from the checkpoint.
            return ContextBreakdownAttachment(
                delivery="inline",
                estimated_tokens=IMAGE_TOKEN_ESTIMATE if ref.is_image else None,
            )
        if native:
            # Only a decodable data URI materializes; anything else reaches the
            # CLI as a "could not be loaded" marker.
            if not _materializes(ref):
                return ContextBreakdownAttachment(
                    filename=ref.filename, bytes=size or None, delivery="missing"
                )
            return ContextBreakdownAttachment(
                filename=ref.filename, bytes=size, delivery="workspace"
            )
        if (
            text_files_only
            and not ref.is_image
            and ref.data_uri is not None
            and not inline_file_is_text(data_uri_media_type(ref.data_uri))
        ):
            return ContextBreakdownAttachment(
                filename=ref.filename, bytes=size, delivery="missing"
            )
        return ContextBreakdownAttachment(
            filename=ref.filename,
            bytes=size,
            delivery="inline",
            estimated_tokens=estimate_attachment_tokens(
                is_image=ref.is_image, content_type=None, filename=ref.filename, size=size
            ),
        )
    stored = lookup_file(ref.file_id)
    if stored is None:
        return ContextBreakdownAttachment(
            file_id=ref.file_id, filename=ref.filename, delivery="missing"
        )
    filename = stored.filename or ref.filename
    content_type = stored.content_type
    if not attachment_is_inlined(filename, stored.source_metadata, native=native):
        return ContextBreakdownAttachment(
            file_id=ref.file_id,
            filename=filename,
            content_type=content_type,
            bytes=stored.bytes,
            delivery="workspace",
        )
    if (
        text_files_only
        and not ref.is_image
        and not inline_file_is_text(inline_file_media_type(content_type, filename))
    ):
        return ContextBreakdownAttachment(
            file_id=ref.file_id,
            filename=filename,
            content_type=content_type,
            bytes=stored.bytes,
            delivery="missing",
        )
    return ContextBreakdownAttachment(
        file_id=ref.file_id,
        filename=filename,
        content_type=content_type,
        bytes=stored.bytes,
        delivery="inline",
        estimated_tokens=estimate_attachment_tokens(
            is_image=ref.is_image,
            content_type=content_type,
            filename=filename,
            size=stored.bytes,
        ),
    )


def _plural(count: int, noun: str) -> str:
    """``"1 tool"`` / ``"2 tools"``."""
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _instruction_categories(
    spec: AgentSpec | None, harness: str | None, tool_schemas: Sequence[dict[str, Any]]
) -> list[ContextBreakdownCategory]:
    """The system-prompt row, and the skill-listing row when the prompt carries one."""
    if spec is None:
        return [
            ContextBreakdownCategory(
                kind="system_prompt",
                source="unknown",
                detail="The agent's configuration could not be loaded",
            )
        ]
    delivered = compose_delivered_instructions(spec, harness, tool_schemas=tool_schemas)
    if delivered.text is None:
        not_delivered = delivered.delivery is InstructionDelivery.NOT_DELIVERED
        return [
            ContextBreakdownCategory(
                kind="system_prompt",
                source="unknown",
                detail=(
                    "Not delivered by this harness"
                    if not_delivered
                    else "This harness does not declare how it receives instructions"
                ),
            )
        ]
    detail = "Agent instructions and Omnigent guidance"
    if delivered.delivery is InstructionDelivery.FIRST_USER_PREFIX:
        detail += ", sent with the first message"
    listing_tokens = estimate_text_tokens(delivered.skill_listing or "")
    # The listing is part of the composed text, so it is not counted twice.
    prompt_tokens = max(estimate_text_tokens(delivered.text or "") - listing_tokens, 0)
    categories = [
        ContextBreakdownCategory(
            kind="system_prompt", tokens=prompt_tokens, source="estimated", detail=detail
        )
    ]
    if delivered.skill_listing is not None:
        categories.append(
            ContextBreakdownCategory(
                kind="skills", tokens=listing_tokens, source="estimated", count=len(spec.skills)
            )
        )
    return categories


def _mcp_servers_detail(tools: ToolSources) -> str:
    """``"MCP: github, linear"``."""
    return f"MCP: {', '.join(tools.mcp_servers)}"


def _tools_category(tools: ToolSources | None) -> ContextBreakdownCategory:
    """The tool-definitions row: sources are listed, schema size is not known here."""
    if tools is None:
        return ContextBreakdownCategory(
            kind="tools", source="unknown", detail="The agent's configuration could not be loaded"
        )
    parts: list[str] = []
    if tools.mcp_servers:
        parts.append(_mcp_servers_detail(tools))
    if tools.builtin_tool_count:
        parts.append(_plural(tools.builtin_tool_count, "built-in tool"))
    if tools.local_tool_count:
        parts.append(_plural(tools.local_tool_count, "agent tool"))
    return ContextBreakdownCategory(
        kind="tools",
        source="unknown",
        detail=" · ".join(parts) if parts else "Harness and Omnigent tools only",
    )


def _attachments_category(
    attachments: list[ContextBreakdownAttachment],
) -> ContextBreakdownCategory | None:
    """The attachments row, totalling the inline ones that have an estimate."""
    if not attachments:
        return None
    inline = [attachment for attachment in attachments if attachment.delivery == "inline"]
    unestimated = sum(1 for attachment in inline if attachment.estimated_tokens is None)
    return ContextBreakdownCategory(
        kind="attachments",
        tokens=sum(attachment.estimated_tokens or 0 for attachment in inline),
        source="estimated",
        count=len(attachments),
        detail=(
            f"Plus {unestimated} sent without an estimate, counted in Other"
            if unestimated
            else None
        ),
    )


def _history_items(count: int) -> str:
    """``"1 message or tool call"`` / ``"12 messages and tool calls"``."""
    return f"{count} {'message or tool call' if count == 1 else 'messages and tool calls'}"


def _summarized_detail(history: HistoryEstimate) -> str | None:
    """``"3 earlier items replaced by a summary"``, or ``None`` without a compaction."""
    if not history.summarized_item_count:
        return None
    at_least = "at least " if history.summarized_partial else ""
    items = "item" if history.summarized_item_count == 1 else "items"
    return f"{at_least}{history.summarized_item_count} earlier {items} replaced by a summary"


def _history_category(history: HistoryEstimate, *, sized: bool) -> ContextBreakdownCategory:
    """The conversation-history row; unsized for a harness that keeps its own history."""
    count = f"{'At least ' if history.partial else ''}{_history_items(history.item_count)}"
    if not sized:
        return ContextBreakdownCategory(
            kind="history",
            source="unknown",
            count=history.item_count,
            detail=f"{count} stored; this harness keeps its own history",
        )
    parts = [count]
    if summarized := _summarized_detail(history):
        parts.append(summarized)
    return ContextBreakdownCategory(
        kind="history",
        tokens=history.estimated_tokens,
        source="estimated",
        count=history.item_count,
        detail=" · ".join(parts),
    )


def _runner_categories(
    reported: TurnContextBreakdown,
    *,
    tools: ToolSources | None = None,
    history: HistoryEstimate | None = None,
    listed_attachments: int = 0,
    skip_empty: bool = False,
) -> list[ContextBreakdownCategory]:
    """
    Rows from the request the runner sent, in display order.

    :param reported: The runner's per-turn breakdown.
    :param tools: The agent's declared tool sources, named beside the count.
    :param history: The server's scan, for its compaction note.
    :param listed_attachments: Attachments the response lists per file, so
        their heading shows even when the runner inlined none.
    :param skip_empty: Leave out rows without tokens, as a failed attempt does.
    """
    tool_parts = [_plural(reported.tool_count, "tool")]
    if tools is not None and tools.mcp_servers:
        tool_parts.append(_mcp_servers_detail(tools))
    history_parts = [_history_items(reported.history_item_count)]
    if reported.omitted_history_count:
        history_parts.append(
            f"{reported.omitted_history_count} earlier omitted to fit the window after a restart"
        )
    if history is not None and (summarized := _summarized_detail(history)):
        history_parts.append(summarized)

    def row(
        kind: str, tokens: int, count: int | None = None, detail: str | None = None
    ) -> ContextBreakdownCategory:
        return ContextBreakdownCategory.model_validate(
            {
                "kind": kind,
                "tokens": tokens,
                "source": "estimated",
                "origin": "runner",
                "count": count,
                "detail": detail,
            }
        )

    rows = [
        row(
            "system_prompt",
            reported.system_tokens,
            # A failed attempt is not "the last turn"; its heading says what it is.
            detail=None if skip_empty else "Instructions the runner sent on the last turn",
        ),
        row("tools", reported.tool_tokens, reported.tool_count, " · ".join(tool_parts)),
    ]
    if reported.attachment_count or listed_attachments:
        unestimated = reported.unestimated_attachment_count
        rows.append(
            row(
                "attachments",
                reported.attachment_tokens,
                # The files listed under the row come from stored history.
                listed_attachments or reported.attachment_count,
                f"Plus {unestimated} sent without an estimate, counted in Other"
                if unestimated
                else None,
            )
        )
    rows.append(
        row(
            "history",
            reported.history_tokens,
            reported.history_item_count,
            " · ".join(history_parts),
        )
    )
    rows.append(row("message", reported.message_tokens))
    if skip_empty:
        return [category for category in rows if category.tokens]
    return rows


def parse_turn_breakdown(raw: object) -> TurnContextBreakdown | None:
    """
    Validate a runner-reported breakdown from an event payload or stored document.

    :param raw: A JSON object, or anything else.
    :returns: The breakdown, or ``None`` when absent or malformed.
    """
    if not isinstance(raw, Mapping):
        return None
    try:
        return TurnContextBreakdown.model_validate(raw)
    except ValidationError:
        return None


def overflow_breakdown(error: object) -> TurnContextBreakdown | None:
    """
    The attempted-request breakdown of a context-overflow failure.

    An in-process harness can report an overflow under a generic code, so
    its message is checked too, for the phrases only an overflow uses.

    :param error: A turn failure's ``error`` object, e.g.
        ``{"code": "context_length_exceeded", "context_breakdown": {...}}``.
    :returns: The breakdown when *error* is an overflow that carries one, else ``None``.
    """
    if not isinstance(error, Mapping) or "context_breakdown" not in error:
        return None
    code = error.get("code")
    message = error.get("message")
    if not (
        (isinstance(code, str) and code in CONTEXT_EXCEEDED_CODES)
        or (isinstance(message, str) and is_context_overflow_message(message, specific_only=True))
    ):
        return None
    return parse_turn_breakdown(error.get("context_breakdown"))


# Keys of the stored per-session document (``ConversationStore.merge_context_breakdown``).
_REPORTED_KEY = "reported"
_REPORTED_TOTAL_KEY = "context_tokens"
_FAILED_ATTEMPT_KEY = "failed_attempt"


def completed_turn_updates(usage: Mapping[str, Any]) -> dict[str, Any | None]:
    """
    Stored-document updates for a completed turn.

    The turn's report replaces the previous one (an absent or malformed one,
    or a turn that measured nothing, clears it) and supersedes any earlier
    failed attempt. The measured total is kept beside it so a later total
    from elsewhere retires the report.

    :param usage: The ``response.usage`` object of a ``response.completed`` event.
    :returns: Updates for :meth:`ConversationStore.merge_context_breakdown`.
    """
    reported = parse_turn_breakdown(usage.get("context_breakdown"))
    total = usage.get("context_tokens")
    if reported is None or not isinstance(total, int) or isinstance(total, bool):
        return {_REPORTED_KEY: None, _REPORTED_TOTAL_KEY: None, _FAILED_ATTEMPT_KEY: None}
    return {
        _REPORTED_KEY: reported.model_dump(exclude_defaults=True),
        _REPORTED_TOTAL_KEY: total,
        _FAILED_ATTEMPT_KEY: None,
    }


def failed_turn_updates(error: object) -> dict[str, Any | None]:
    """
    Stored-document updates for a turn that overflowed the context window.

    :param error: The failed turn's ``error`` object.
    :returns: The failed-attempt update, or ``{}`` when the failure is not an
        overflow with a breakdown.
    """
    breakdown = overflow_breakdown(error)
    if breakdown is None:
        return {}
    return {_FAILED_ATTEMPT_KEY: breakdown.model_dump(exclude_defaults=True)}


# What the remainder row absorbs for each row that carries no figure of its own.
_UNSIZED_ROW_NOUNS = {
    "system_prompt": "instructions",
    "tools": "tool schemas",
    "history": "conversation history",
}


def remainder_categories(
    categories: Sequence[ContextBreakdownCategory], measured: ContextBreakdownMeasured
) -> tuple[list[ContextBreakdownCategory], bool]:
    """
    The rows derived from the measured total: what the itemized rows leave over.

    :param categories: The itemized rows; rows without a figure count as ``0``.
    :param measured: The provider-reported usage the rows are relative to.
    :returns: The ``"other"`` row, plus ``"free"`` when the window is known,
        and whether the itemized estimates exceed the measured total.
    """
    itemized = sum(category.tokens or 0 for category in categories)
    exceeded = itemized > measured.total_tokens
    if exceeded:
        # The history can also be newer than the measurement, e.g. mid-turn.
        detail = "The estimates above add up to more than the last measured total"
    else:
        unsized = [
            _UNSIZED_ROW_NOUNS[category.kind]
            for category in categories
            if category.tokens is None and category.kind in _UNSIZED_ROW_NOUNS
        ]
        parts = ", ".join([*unsized, "content the harness adds itself"])
        detail = f"{parts[0].upper()}{parts[1:]}"
    derived = [
        ContextBreakdownCategory(
            kind="other",
            tokens=max(measured.total_tokens - itemized, 0),
            source="estimated",
            detail=detail,
        )
    ]
    if measured.context_window is not None:
        derived.append(
            ContextBreakdownCategory(
                kind="free",
                tokens=max(measured.context_window - measured.total_tokens, 0),
                source="measured",
            )
        )
    return derived, exceeded


def build_context_breakdown(
    session_id: str,
    *,
    spec: AgentSpec | None,
    harness: str | None,
    items_newest_first: Iterable[ConversationItem],
    lookup_file: Callable[[str], StoredFile | None],
    measured: ContextBreakdownMeasured | None = None,
    tool_schemas: Sequence[dict[str, Any]] = (),
    runner_report: Mapping[str, Any] | None = None,
    max_items: int = MAX_SCANNED_ITEMS,
) -> SessionContextBreakdown:
    """
    Resolve what fills a session's context window into display rows.

    :param session_id: The session, e.g. ``"conv_abc123"``.
    :param spec: The session's agent spec with MCP selections applied, or ``None`` when it could
        not load (the prompt and tool rows then carry no figures).
    :param harness: The session's canonical harness, e.g. ``"claude-sdk"``.
    :param items_newest_first: The session's items in descending position.
    :param lookup_file: Returns the session's stored file for an id, or ``None``.
    :param measured: The provider-reported usage, or ``None`` when the harness
        has reported none (no remainder rows are then derived).
    :param tool_schemas: Tool schemas the instructions are composed with; the
        runner composes with none, so the default matches a real turn.
    :param runner_report: The stored runner document
        (:meth:`ConversationStore.get_context_breakdown`), or ``None``. Its
        report replaces the server's rows only while it belongs to the
        measured total.
    :param max_items: Items to read before marking the history partial.
    :returns: The resolved breakdown.
    """
    native = is_native_harness(harness)
    history, refs = scan_history(
        items_newest_first, session_id=session_id, native=native, max_items=max_items
    )
    text_files_only = canonicalize_harness(harness) in TEXT_FILE_ONLY_HARNESSES
    attachments = [
        resolve_attachment(ref, lookup_file, native=native, text_files_only=text_files_only)
        for ref in refs
    ]
    sized_history = not native or canonicalize_harness(harness) in _SIZED_NATIVE_HISTORY_HARNESSES
    tools = summarize_tools(spec) if spec else None
    # A native harness never reports; a document from before an in-place
    # switch to one describes another harness's requests.
    stored = {} if native else (runner_report or {})
    reported = parse_turn_breakdown(stored.get(_REPORTED_KEY))
    if (
        reported is not None
        and measured is not None
        and stored.get(_REPORTED_TOTAL_KEY) == measured.total_tokens
    ):
        categories = _runner_categories(
            reported, tools=tools, history=history, listed_attachments=len(attachments)
        )
    else:
        categories = _instruction_categories(spec, harness, tool_schemas)
        categories.append(_tools_category(tools))
        attachments_category = _attachments_category(attachments)
        if attachments_category is not None:
            categories.append(attachments_category)
        categories.append(_history_category(history, sized=sized_history))
    attempt = parse_turn_breakdown(stored.get(_FAILED_ATTEMPT_KEY))
    exceeded = False
    if measured is not None:
        derived, exceeded = remainder_categories(categories, measured)
        categories.extend(derived)
    return SessionContextBreakdown(
        session_id=session_id,
        measured=measured,
        categories=categories,
        estimates_exceed_measured=exceeded,
        attachments=attachments,
        bytes_per_token=APPROX_BYTES_PER_TOKEN,
        failed_attempt=(
            ContextBreakdownFailedAttempt(
                total_tokens=attempt.total_tokens,
                categories=_runner_categories(attempt, skip_empty=True),
            )
            if attempt is not None
            else None
        ),
    )
