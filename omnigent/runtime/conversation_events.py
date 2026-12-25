"""Shared conversation-item conversion for runner events and streamed text."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from omnigent.entities import ErrorData, NewConversationItem
from omnigent.entities.conversation import ResourceEventData, parse_item_data

# Preserve the historical conversion diagnostics for existing log consumers.
_logger = logging.getLogger("omnigent.server.routes.sessions")

TERMINAL_RESPONSE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "response.completed",
        "response.failed",
        "response.cancelled",
        "response.incomplete",
    }
)


def normalized_assistant_text(parts: list[str]) -> str:
    """Suppress whitespace-only segments while retaining authored text byte-for-byte."""
    text = "".join(parts)
    return text if text.strip() else ""


@dataclass
class ConversationEventAccumulator:
    """Track a relay's text and tool pairing, or one admitted turn's events.

    Observation does not acknowledge persistence or finalize a response. At a
    text boundary, the caller flushes ``normalized_text()`` and clears ``text``
    only after acknowledgement or deliberate suppression; a failed append leaves
    the buffer intact for the caller's recovery policy. Terminal observation retains
    ``response_id`` for final text and error attribution. A reusable relay clears
    that ID after terminal handling; a turn-scoped consumer discards the instance.

    Keep tool-response mappings while late outputs can still arrive, and obtain
    their owner through ``item_response_id(event)`` rather than the latest ID.
    """

    text: list[str] = field(default_factory=list)
    response_id: str | None = None
    model_id: str | None = None
    tool_response_ids: dict[str, str] = field(default_factory=dict)
    segment_started: bool = False

    def normalized_text(self) -> str:
        return normalized_assistant_text(self.text)

    def adopt_runner_segment(self, segment: object) -> None:
        if not self.segment_started and isinstance(segment, dict):
            text = segment.get("text")
            if isinstance(text, str) and text.endswith("".join(self.text)):
                self.text[:] = [text]
                response_id = segment.get("response_id")
                if self.response_id is None and isinstance(response_id, str):
                    self.response_id = response_id
                model_id = segment.get("model_id")
                if self.model_id is None and isinstance(model_id, str):
                    self.model_id = model_id
        self.segment_started = True

    def runner_segment(self, event: dict[str, Any], wanted: bool) -> dict[str, Any] | None:
        self.observe(event)
        if not self.text or not self.text_boundaries(event):
            return None
        segment = (
            {
                "text": "".join(self.text),
                "response_id": self.response_id,
                "model_id": self.model_id,
            }
            if wanted
            else None
        )
        self.text.clear()
        return segment

    def observe(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "session.status" and event.get("status") == "running":
            self.text.clear()
            self.segment_started = True
            return
        if event_type == "response.in_progress":
            response = event.get("response", {})
            response_id = response.get("id")
            if isinstance(response_id, str) and response_id:
                self.response_id = response_id
            model = response.get("model")
            if isinstance(model, str) and model:
                self.model_id = model
        # Message-scoped deltas commit through their own message item.
        if event_type == "response.output_text.delta" and not event.get("message_id"):
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                self.text.append(delta)
        item = event.get("item")
        if not isinstance(item, dict):
            return
        call_id = item.get("call_id")
        if (
            item.get("type") == "function_call"
            and item.get("status") == "completed"
            and isinstance(call_id, str)
            and self.response_id is not None
        ):
            # Outputs can arrive after a later response has replaced the turn ID.
            # Keep the call's original ID even when parsing its item fails.
            self.tool_response_ids[call_id] = self.response_id

    def item_response_id(self, event: dict[str, Any]) -> str | None:
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "function_call_output":
            call_id = item.get("call_id")
            if isinstance(call_id, str) and call_id in self.tool_response_ids:
                return self.tool_response_ids[call_id]
        return self.response_id

    def text_boundaries(
        self, event: dict[str, Any]
    ) -> tuple[Literal["child", "tool", "terminal"], ...]:
        boundaries: list[Literal["child", "tool", "terminal"]] = []
        if event.get("type") == "session.created":
            child_id = event.get("child_session_id")
            if isinstance(child_id, str) and child_id:
                boundaries.append("child")
        item = event.get("item")
        if (
            isinstance(item, dict)
            and item.get("type") == "function_call"
            and item.get("status") == "completed"
        ):
            boundaries.append("tool")
        if event.get("type") in TERMINAL_RESPONSE_EVENT_TYPES:
            boundaries.append("terminal")
        return tuple(boundaries)

    def final_model(self, event: dict[str, Any]) -> str | None:
        response = event.get("response")
        model = response.get("model") if isinstance(response, dict) else None
        return model if isinstance(model, str) and model else self.model_id


def assistant_text_item(
    text: str, response_id: str | None, model_id: str | None
) -> NewConversationItem:
    """Build the same assistant record for streamed and terminal text segments."""
    return NewConversationItem(
        type="message",
        response_id=response_id or f"turn_{uuid.uuid4().hex}",
        data=parse_item_data(
            "message",
            {
                "type": "message",
                "role": "assistant",
                "agent": model_id or "unknown",
                "content": [{"type": "output_text", "text": text}],
            },
        ),
    )


def persistent_item_from_event(
    event: dict[str, Any],
    response_id: str | None = None,
) -> NewConversationItem | None:
    """
    Extract a persistable conversation item from a runner SSE event.

    Returns a ``NewConversationItem`` for:

    - ``response.output_item.done`` events carrying an assistant
      message, function_call, or function_call_output.
    - ``compaction`` events carrying a conversation summary from
      the runner's compaction system.

    Returns ``None`` for all other events (transient deltas, turn
    lifecycle, compaction progress indicators, etc.).

    :param event: Parsed SSE event dict from the runner stream.
    :param response_id: Response owner from
        ``ConversationEventAccumulator.item_response_id(event)`` after observing
        the event. A late tool output retains its call's original response even
        after another response starts. Falls back to a fresh uuid when unavailable.
    :returns: A ``NewConversationItem`` ready for
        ``conv_store.append()``, or ``None``.
    """
    evt_type = event.get("type")

    if evt_type == "compaction":
        try:
            data = parse_item_data("compaction", event)
        except (ValueError, TypeError):
            _logger.warning("Failed to parse compaction item from SSE")
            return None

        return NewConversationItem(
            type="compaction",
            response_id=f"compact_{uuid.uuid4().hex}",
            data=data,
        )

    if evt_type != "response.output_item.done":
        return None
    item = event.get("item")
    if not isinstance(item, dict):
        return None
    item_type = item.get("type")
    if item_type not in ("message", "function_call", "function_call_output"):
        return None
    # Skip transient observed function_call events (status
    # ``in_progress`` / ``action_required``).  Only ``completed``
    # function_calls are durable — the scaffold emits them after
    # the dispatch Future resolves.  Persisting interim statuses
    # creates orphan conversation items whose spinners never
    # resolve in the web UI.
    if item_type == "function_call" and item.get("status") != "completed":
        return None
    try:
        data = parse_item_data(item_type, item)
    except (ValueError, TypeError):
        _logger.warning(
            "Failed to parse persistent item from SSE: %s",
            item_type,
        )
        return None

    return NewConversationItem(
        type=item_type,
        response_id=response_id or f"turn_{uuid.uuid4().hex}",
        data=data,
    )


def resource_item_from_event(
    session_id: str,
    event: dict[str, Any],
) -> NewConversationItem | None:
    """
    Build a ``resource_event`` conversation item from a runner SSE event.

    The runner emits ``session.resource.created`` /
    ``session.resource.deleted`` when an agent tool
    (``sys_terminal_launch`` / ``sys_terminal_close``) materializes or
    tears down a session resource mid-turn. The relay republishes the
    raw event onto the live ``session_stream`` (so connected clients
    update instantly); this helper produces the durable conversation
    item so a client that reconnects mid-turn rediscovers the resource
    in the snapshot — matching the REST resource path
    (:func:`_publish_and_persist_resource_event`).

    Returns ``None`` for every other event type, and for malformed
    resource events (missing id / type) so a bad frame can't poison
    the relay.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param event: Parsed SSE event dict from the runner stream.
    :returns: A ``resource_event`` :class:`NewConversationItem`, or
        ``None``.
    """
    evt_type = event.get("type")
    if evt_type == "session.resource.created":
        resource = event.get("resource")
        if not isinstance(resource, dict):
            return None
        resource_id = resource.get("id")
        resource_type = resource.get("type")
    elif evt_type == "session.resource.deleted":
        resource = None
        resource_id = event.get("resource_id")
        resource_type = event.get("resource_type")
    else:
        return None

    # Require non-empty id/type. ``isinstance(x, str)`` alone admits
    # ``""``, which would persist a malformed resource_event item the
    # snapshot can't resolve back to a real resource. Drop the frame
    # instead — the snapshot endpoint stays the source of truth.
    if not resource_id or not isinstance(resource_id, str):
        return None
    if not resource_type or not isinstance(resource_type, str):
        return None

    return NewConversationItem(
        type="resource_event",
        response_id=session_id,
        data=ResourceEventData(
            event_type=evt_type,
            resource_id=resource_id,
            resource_type=resource_type,
            resource=resource,
        ),
    )


def routing_item_from_event(
    event: dict[str, Any],
) -> NewConversationItem | None:
    """
    Build a ``routing_decision`` conversation item from a runner SSE event.

    The runner's cost advisor emits a ``response.output_item.done`` with a
    ``routing_decision`` item at the START of an advised turn (the
    intelligent model router's pick). This produces the durable,
    display-only transcript item so the pick survives reload at the right
    position (BEFORE the turn's assistant output); the relay also
    re-publishes a live event carrying the persisted item id so the live
    chip and a turn-start snapshot refetch dedup by the same id (no
    double render).

    Returns ``None`` for every other event, and for a malformed routing
    item (empty model) so a bad frame can't poison the relay.

    :param event: Parsed SSE event dict from the runner stream.
    :returns: A ``routing_decision`` :class:`NewConversationItem`, or
        ``None``.
    """
    if event.get("type") != "response.output_item.done":
        return None
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != "routing_decision":
        return None
    try:
        data = parse_item_data("routing_decision", item)
    except (ValueError, TypeError):
        _logger.warning("Failed to parse routing_decision item from SSE")
        return None
    # No turn response_id exists yet (emitted before response.in_progress),
    # so stamp a fresh routing id — the chip renders as its own standalone
    # line at turn start.
    return NewConversationItem(
        type="routing_decision",
        response_id=f"routing_{uuid.uuid4().hex}",
        data=data,
    )


def _optional_error_text(value: object) -> str | None:
    """Return *value* when it is a non-empty string, else ``None``."""
    return value if isinstance(value, str) and value.strip() else None


def error_item_from_event(
    event: dict[str, Any],
    response_id: str | None = None,
) -> NewConversationItem | None:
    """
    Build a durable ``error`` item from a runner error SSE event.

    The web UI already renders live ``response.error`` and
    ``response.failed`` error payloads as real error banners. This
    helper mirrors turn-scoped payloads into conversation history so the
    banner survives refresh/reconnect.

    A bare ``response.error`` emitted before ``response.in_progress`` is
    a session/startup signal, not a transcript turn. Leaving it live-only
    avoids creating an orphan banner at the top of the transcript; when
    a user sends a message into the failed native terminal, the AP-side
    fast-fail path records that user item and its sibling error in order.

    :param event: Parsed runner SSE event.
    :param response_id: Current response id, e.g. ``"resp_abc123"``.
        ``None`` means no turn is active.
    :returns: A ``type="error"`` item, or ``None`` when the event has
        no structured error payload or is not tied to a turn.
    """
    evt_type = event.get("type")
    raw_error: Any
    source = event.get("source")
    if evt_type == "response.error":
        if response_id is None:
            return None
        raw_error = event.get("error")
    elif evt_type == "response.failed":
        raw_response = event.get("response")
        raw_error = raw_response.get("error") if isinstance(raw_response, dict) else None
        if raw_error is None:
            raw_error = event.get("error")
        source = event.get("source") or "execution"
        if response_id is None and isinstance(raw_response, dict):
            raw_response_id = raw_response.get("id")
            if isinstance(raw_response_id, str) and raw_response_id:
                response_id = raw_response_id
    else:
        return None
    if response_id is None:
        return None
    if not isinstance(raw_error, dict):
        return None
    raw_code = raw_error.get("code")
    raw_message = raw_error.get("message")
    if not isinstance(raw_code, str) or not raw_code.strip():
        return None
    if not isinstance(raw_message, str) or not raw_message.strip():
        return None
    if source not in ("llm", "execution", "tool", "harness"):
        source = "execution"
    return NewConversationItem(
        type="error",
        response_id=response_id,
        data=ErrorData(
            source=source,
            code=raw_code,
            message=raw_message,
            # A classified failure's headline and next step must survive a
            # reload, or the card loses its sign-in link once it comes from
            # history instead of the live stream.
            title=_optional_error_text(raw_error.get("title")),
            cause=_optional_error_text(raw_error.get("cause")),
            remediation=_optional_error_text(raw_error.get("remediation")),
        ),
    )
