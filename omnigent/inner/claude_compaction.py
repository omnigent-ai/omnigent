"""Capture Claude's compacted context without a native transcript on disk."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from copy import copy
from typing import TYPE_CHECKING

from omnigent.inner.executor import Message

if TYPE_CHECKING:
    from claude_agent_sdk import ClaudeAgentOptions, Transport

logger = logging.getLogger(__name__)


class ClaudeCompactionTranscript:
    """Keep the live context and export only fully observed compactions.

    Raw frames preserve content that the SDK's message parser drops, including
    image blocks and the synthetic-summary marker. The cache belongs to one
    client and shrinks to the retained context at each compaction boundary.

    :param resumed: The client resumed a Claude session, so its context holds
        messages this stream never carried; a checkpoint that retains any
        unobserved record is withheld rather than exported without it.
    """

    def __init__(self, *, resumed: bool = False) -> None:
        self._resumed = resumed
        self.generation = 0
        self.token_count = 0
        self._messages: dict[str, Message] = {}
        self._boundary: Message | None = None
        self._valid_checkpoint = False

    def observe(self, frame: Message) -> None:
        """Observe a root-session frame before the SDK parses it.

        :param frame: Raw CLI output, including replayed user messages.
        """
        if frame.get("parent_tool_use_id") or frame.get("isSidechain"):
            return
        if frame.get("type") == "result":
            self._boundary = None
            return
        if frame.get("type") == "system" and frame.get("subtype") == "compact_boundary":
            self.generation += 1
            self._boundary = frame
            self._valid_checkpoint = False
            metadata = frame.get("compact_metadata")
            tokens = metadata.get("post_tokens") if isinstance(metadata, dict) else None
            self.token_count = tokens if isinstance(tokens, int) else 0
            return
        if frame.get("type") not in {"user", "assistant"}:
            return
        uuid = frame.get("uuid")
        message = frame.get("message")
        if not isinstance(uuid, str) or not isinstance(message, dict):
            return
        content = message.get("content")
        if not isinstance(content, (str, list)):
            return
        entry: Message = {"type": "message", "role": frame["type"], "content": content}
        if self._boundary is not None:
            is_summary = frame["type"] == "user" and (
                frame.get("isSynthetic") or frame.get("isCompactSummary")
            )
            retained = self._retained_messages(uuid, self._boundary) if is_summary else None
            self._boundary = None
            if is_summary and retained is None:
                self._messages = {uuid: entry}
                return
            if retained is not None:
                before, after = retained
                self._messages = {**before, uuid: entry, **after}
                self._valid_checkpoint = bool(content)
                return
        self._messages[uuid] = entry

    def _retained_messages(
        self, summary_uuid: str, boundary: Message
    ) -> tuple[dict[str, Message], dict[str, Message]] | None:
        metadata = boundary.get("compact_metadata", {})
        if not isinstance(metadata, dict):
            return None
        preserved = metadata.get("preserved_messages")
        if preserved is not None:
            if not isinstance(preserved, dict):
                return None
            uuids = preserved.get("all_uuids", preserved.get("uuids"))
            if not isinstance(uuids, list) or not all(isinstance(uuid, str) for uuid in uuids):
                return None
        else:
            preserved = metadata.get("preserved_segment")
            if preserved is None:
                return {}, {}
            if not isinstance(preserved, dict):
                return None
            ordered = list(self._messages)
            if preserved.get("head_uuid") not in self._messages:
                logger.warning(
                    "Skipping Claude compaction checkpoint: retained segment head "
                    "was not observed (boundary=%s, head=%s).",
                    boundary.get("uuid"),
                    preserved.get("head_uuid"),
                )
                return None
            # The tail is often a hook-summary record; the segment then runs to the boundary.
            uuids = ordered[ordered.index(preserved["head_uuid"]) :]
            tail = preserved.get("tail_uuid")
            if isinstance(tail, str) and tail in uuids:
                uuids = uuids[: uuids.index(tail) + 1]
            elif tail in self._messages:
                return None  # the tail precedes the head: inconsistent metadata
        # Retained IDs also name hook summaries and attachments, which never reach stdout.
        # shortcut: an unstreamed retained message is dropped too; require the IDs once
        # the CLI marks which ones are conversation messages.
        unobserved = [uuid for uuid in uuids if uuid not in self._messages]
        if unobserved and self._resumed:
            return None
        if unobserved:
            logger.info(
                "Claude compaction retained %d records absent from the CLI stream (boundary=%s).",
                len(unobserved),
                boundary.get("uuid"),
            )
        retained = {uuid: self._messages[uuid] for uuid in uuids if uuid in self._messages}
        anchor = preserved.get("anchor_uuid")
        if anchor == summary_uuid:
            return {}, retained
        if anchor == boundary.get("uuid"):
            return retained, {}
        return None

    def invalidate(self) -> None:
        """Withhold checkpoints until the next complete compaction."""
        self._boundary = None
        self._valid_checkpoint = False

    def checkpoint_since(self, generation: int) -> list[Message] | None:
        """Return current context only after a new, complete summary arrives.

        :param generation: Compaction generation observed before starting the turn.
        :returns: Replayable context, or ``None`` if no new complete checkpoint exists.
        """
        if self.generation == generation or not self._valid_checkpoint:
            return None
        return list(self._messages.values())


def compaction_transport(
    options: ClaudeAgentOptions,
    transcript: ClaudeCompactionTranscript,
    *,
    elicitation_handler: Callable[[Message], Awaitable[Message]] | None = None,
) -> Transport:
    """Tap the CLI transport before SDK parsing loses checkpoint fields.

    :param options: Client launch options; caller-owned permission settings are preserved.
    :param transcript: Recorder scoped to this client's lifetime.
    :param elicitation_handler: Answer MCP requests unsupported by the SDK's control router.
    :returns: SDK subprocess transport that records raw frames before forwarding them.
    """
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    elicitation_tasks: dict[str, asyncio.Task[None]] = {}
    closing = False

    class CapturingTransport(SubprocessCLITransport):
        async def _answer_elicitation(
            self,
            request_id: str,
            request: Message,
            handler: Callable[[Message], Awaitable[Message]],
        ) -> None:
            try:
                response = await handler(request)
                await self.write(
                    json.dumps(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": request_id,
                                "response": response,
                            },
                        }
                    )
                    + "\n"
                )
            except Exception:
                logger.exception("Failed to answer Claude MCP elicitation")
            finally:
                elicitation_tasks.pop(request_id, None)

        async def read_messages(self) -> AsyncIterator[Message]:
            async for frame in super().read_messages():
                request_id = frame.get("request_id")
                request = frame.get("request")
                if (
                    elicitation_handler is not None
                    and frame.get("type") == "control_request"
                    and isinstance(request_id, str)
                    and isinstance(request, dict)
                    and request.get("subtype") == "elicitation"
                ):
                    if not closing:
                        if request_id in elicitation_tasks:
                            logger.warning("Ignoring duplicate Claude MCP elicitation request ID")
                        else:
                            elicitation_tasks[request_id] = asyncio.create_task(
                                self._answer_elicitation(request_id, request, elicitation_handler)
                            )
                    continue
                if frame.get("type") == "control_cancel_request" and isinstance(request_id, str):
                    pending = elicitation_tasks.get(request_id)
                    if pending is not None:
                        pending.cancel()
                        continue
                try:
                    transcript.observe(frame)
                except Exception:
                    # Checkpoints are best-effort; a recorder fault must not end the session.
                    logger.warning("Failed to record Claude compaction frame", exc_info=True)
                    transcript.invalidate()
                yield frame

        async def cancel_pending_elicitations(self) -> None:
            nonlocal closing
            closing = True
            pending = [task for task in elicitation_tasks.values() if not task.done()]
            if not pending:
                return
            owner_loop = pending[0].get_loop()
            if owner_loop is not asyncio.get_running_loop():
                if owner_loop.is_running():
                    await asyncio.wrap_future(
                        asyncio.run_coroutine_threadsafe(
                            self.cancel_pending_elicitations(), owner_loop
                        )
                    )
                elif not owner_loop.is_closed():
                    for task in pending:
                        task.cancel()
                return
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        async def close(self) -> None:
            await self.cancel_pending_elicitations()
            await super().close()

    async def streaming_prompt() -> AsyncIterator[Message]:
        return
        yield  # pragma: no cover — selects the SDK's bidirectional transport mode

    # The SDK sets this on its default transport when can_use_tool is supplied.
    transport_options = copy(options)
    if transport_options.can_use_tool:
        transport_options.permission_prompt_tool_name = "stdio"

    def on_stderr(line: str) -> None:
        if options.stderr is not None:
            options.stderr(line)

    transport_options.stderr = on_stderr
    return CapturingTransport(prompt=streaming_prompt(), options=transport_options)
