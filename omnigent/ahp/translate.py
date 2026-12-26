"""Translate Omnigent sessions into AHP state and actions.

Omnigent stores a session as an ordered list of Responses-style items
(``message``, ``function_call``, ``function_call_output``, ``reasoning``) and
streams live changes as ``response.*`` and ``session.*`` events with no
sequence numbers. AHP models a chat as turns, each a user message followed by
response parts, and changes it through ordered actions.

This module is pure: it builds AHP dicts from Omnigent dicts and keeps the
little state needed to turn a live event stream into actions. The connection
in :mod:`omnigent.ahp.connection` assigns sequence numbers and sends them.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Final

from omnigent.ahp.protocol import SessionStatus

#: Tool results longer than this are cut before they are sent to the client.
MAX_TOOL_OUTPUT_CHARS: Final[int] = 8000

#: Omnigent session statuses during which a turn is running.
_ACTIVE_STATUSES: Final[frozenset[str]] = frozenset({"launching", "running", "waiting"})

#: Prefix of the tool-call ids that stand for approval prompts.
ELICITATION_TOOL_PREFIX: Final[str] = "elicitation:"


def iso_timestamp(epoch_seconds: float | int | None) -> str:
    """Format a Unix timestamp as ISO 8601, the form AHP uses for times.

    :param epoch_seconds: Seconds since the epoch, e.g. ``1774118382``; ``None``
        means now.
    :returns: An ISO 8601 string in UTC, e.g. ``"2026-03-21T18:39:42.000Z"``.
    """
    seconds = time.time() if epoch_seconds is None else float(epoch_seconds)
    moment = datetime.fromtimestamp(seconds, tz=UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def status_flags(
    status: str | None,
    *,
    pending_elicitations: int = 0,
    archived: bool = False,
    read: bool = False,
) -> int:
    """Map an Omnigent session status to AHP ``SessionStatus`` flags.

    :param status: Omnigent status, e.g. ``"running"``; ``None`` reads as idle.
    :param pending_elicitations: Approval prompts waiting on the user.
    :param archived: Whether the session is archived.
    :param read: Whether the user has seen the session's latest changes.
    :returns: The flag value, e.g. ``SessionStatus.IN_PROGRESS``.
    """
    if pending_elicitations > 0:
        flags = SessionStatus.INPUT_NEEDED
    elif status in _ACTIVE_STATUSES:
        flags = SessionStatus.IN_PROGRESS
    elif status == "failed":
        flags = SessionStatus.ERROR
    else:
        flags = SessionStatus.IDLE
    if archived:
        flags |= SessionStatus.IS_ARCHIVED
    if read:
        flags |= SessionStatus.IS_READ
    return int(flags)


def is_read(row: dict[str, Any]) -> bool:
    """Whether the user has seen a session, by the web UI's unread rule.

    A session is unread when the user flagged it unread, or when it finished
    changing after the user last saw it. A session the user never opened in
    the web UI counts as read, so old sessions don't all show as new.

    :param row: A session list row, e.g. ``{"updated_at": 1767225600,
        "viewer_last_seen": 1767225500, "viewer_unread": False}``.
    :returns: ``True`` when read.
    """
    if row.get("viewer_unread"):
        return False
    last_seen = row.get("viewer_last_seen")
    if not isinstance(last_seen, int) or row.get("status") in _ACTIVE_STATUSES:
        return True
    updated = row.get("updated_at")
    return not isinstance(updated, int) or updated <= last_seen


def file_uri(path: object) -> str | None:
    """Return the ``file:`` URI of an absolute host path.

    :param path: e.g. ``"/Users/dev/My Project"`` or ``"C:\\work\\repo"``.
    :returns: e.g. ``"file:///Users/dev/My%20Project"``, or ``None`` when
        *path* is not an absolute path (a repository URL, a relative path).
    """
    if not isinstance(path, str) or not path:
        return None
    if path.startswith("/"):
        return PurePosixPath(path).as_uri()
    windows = PureWindowsPath(path)
    if windows.is_absolute():
        return windows.as_uri()
    return None


def working_directories(workspace: object) -> list[str] | None:
    """Return the AHP ``workingDirectories`` for a session's workspace.

    VS Code groups and labels sessions by the first entry, e.g. under
    ``project [Omnigent]``; a session without one lands under "Unknown".
    Only absolute folder paths name a folder on the host. A repository URL
    (a managed host's workspace) is not a working directory.

    :param workspace: The session's ``workspace``, e.g.
        ``"/Users/dev/project"``, a repository URL, or ``None``.
    :returns: e.g. ``["file:///Users/dev/project"]``, or ``None``.
    """
    uri = file_uri(workspace)
    return [uri] if uri is not None else None


def session_summary(row: dict[str, Any], *, uri: str, chat: str, provider: str) -> dict[str, Any]:
    """Build an AHP ``SessionSummary`` from a session list row.

    :param row: A ``GET /v1/sessions`` item or session snapshot, e.g.
        ``{"id": "conv_1", "title": "Fix tests", "status": "idle", ...}``.
    :param uri: The session's AHP URI, e.g. ``"ahp-session:/conv_1"``.
    :param chat: The URI of the session's only chat, e.g. ``"ahp-chat:/conv_1"``.
    :param provider: The AHP provider (Omnigent agent id), e.g. ``"ag_123"``.
    :returns: The summary dict.
    """
    created = row.get("created_at")
    modified = row.get("updated_at") or created
    flags = status_flags(
        row.get("status"),
        pending_elicitations=int(row.get("pending_elicitations_count") or 0),
        archived=bool(row.get("archived")),
        read=is_read(row),
    )
    title = row.get("title") or "Untitled session"
    summary: dict[str, Any] = {
        "resource": uri,
        "provider": provider,
        "title": title,
        "status": flags,
        "createdAt": iso_timestamp(created),
        "modifiedAt": iso_timestamp(modified),
        "chats": [{"resource": chat, "title": title, "status": flags}],
        "defaultChat": chat,
    }
    folders = working_directories(row.get("workspace"))
    if folders is not None:
        summary["workingDirectories"] = folders
    return summary


def _content_text(item: dict[str, Any], part_types: tuple[str, ...]) -> str:
    """Join the text of an item's content parts of the given types.

    :param item: A message or reasoning item.
    :param part_types: Content part types to keep, e.g. ``("output_text",)``.
    :returns: The joined text, ``""`` when there is none.
    """
    content = item.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts = [
        str(part.get("text", ""))
        for part in content
        if isinstance(part, dict) and part.get("type") in part_types
    ]
    return "".join(texts)


def user_text(item: dict[str, Any]) -> str | None:
    """Return a user message's text, or ``None`` when *item* is not a user message."""
    if item.get("type") != "message" or item.get("role") != "user":
        return None
    return _content_text(item, ("input_text", "text"))


def assistant_text(item: dict[str, Any]) -> str | None:
    """Return an assistant message's text, or ``None`` when *item* is not one."""
    if item.get("type") != "message" or item.get("role") != "assistant":
        return None
    return _content_text(item, ("output_text", "text"))


def reasoning_text(item: dict[str, Any]) -> str:
    """Return a reasoning item's visible text (its summary, else its content)."""
    summary = item.get("summary")
    if isinstance(summary, list):
        text = "\n\n".join(
            str(part.get("text", "")) for part in summary if isinstance(part, dict)
        ).strip()
        if text:
            return text
    return _content_text(item, ("reasoning_text", "text"))


_SYSTEM_NOTE_PREFIX = "[System:"
_AGENT_ONLY_SUFFIX = "Call sys_read_inbox to collect."
# VS Code reads this ``Message._meta`` key as the label for a system-initiated turn.
SYSTEM_LABEL_META_KEY = "vscode.chat.systemInitiatedLabel"


def user_message(text: str, kind: str = "user") -> dict[str, Any]:
    """Build an AHP ``Message``.

    :param text: Message text, e.g. ``"Fix the failing test"``.
    :param kind: ``MessageKind``, e.g. ``"user"`` or ``"systemNotification"``.
    :returns: The message dict.
    """
    return {"text": text, "origin": {"kind": kind}}


def consumed_item(event: dict[str, Any]) -> dict[str, Any] | None:
    """The user message a ``session.input.consumed`` event carries, as an item dict.

    Omnigent announces each user message (from any client, and its own
    ``[System: ...]`` notes) this way when it is written to history.

    :param event: The stream event, e.g. ``{"type": "session.input.consumed",
        "data": {"item_id": "msg_1", "type": "message", "data": {"role": "user",
        "content": [...]}}}``.
    :returns: ``{"id": "msg_1", "type": "message", "role": "user", ...}``, or
        ``None`` for anything that is not a visible user message.
    """
    payload = event.get("data")
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("is_meta"):
        return None
    item = {**data, "id": payload.get("item_id"), "type": payload.get("type")}
    return item if user_text(item) is not None else None


def system_note(text: str) -> str | None:
    """The display text of an Omnigent ``[System: ...]`` note.

    :param text: A user-role item's text, e.g. ``"[System: model changed to haiku]"``.
    :returns: ``"Model changed to haiku"``, ``""`` for an empty note, or
        ``None`` when *text* is not a note.
    """
    if not (text.startswith(_SYSTEM_NOTE_PREFIX) and text.endswith("]")):
        return None
    note = text[len(_SYSTEM_NOTE_PREFIX) : -1].strip()
    # Wake notices end with an instruction meant for the agent, not the reader.
    note = note.removesuffix(_AGENT_ONLY_SUFFIX).rstrip()
    return note[:1].upper() + note[1:]


def message_from_user_item(text: str) -> dict[str, Any]:
    """Build the ``Message`` for a user-role item.

    Omnigent writes notes such as ``[System: model changed to haiku]`` as
    user-role items so the agent sees them; the client shows them as system
    notifications reading ``Model changed to haiku``, not as something the
    user typed.

    :param text: The item's text.
    :returns: The message dict.
    """
    note = system_note(text)
    if note is not None:
        message = user_message(note or text, "systemNotification")
        if note:
            message["_meta"] = {SYSTEM_LABEL_META_KEY: note}
        return message
    return user_message(text)


def _truncate(text: str) -> str:
    if len(text) <= MAX_TOOL_OUTPUT_CHARS:
        return text
    return text[:MAX_TOOL_OUTPUT_CHARS] + "\n… (truncated)"


def _tool_output_text(item: dict[str, Any]) -> str:
    output = item.get("output")
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return "".join(str(part.get("text", "")) for part in output if isinstance(part, dict))
    return "" if output is None else str(output)


def _tool_result(name: str, output: str) -> dict[str, Any]:
    result: dict[str, Any] = {"success": True, "pastTenseMessage": f"Ran {name}"}
    if output:
        result["content"] = [{"type": "text", "text": _truncate(output)}]
    return result


def _tool_call_fields(name: str, arguments: str) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "toolName": name,
        "displayName": name,
        "invocationMessage": f"Running {name}",
    }
    if arguments:
        fields["toolInput"] = _truncate(arguments)
    return fields


def _completed_tool_call(call_id: str, name: str, arguments: str, output: str) -> dict[str, Any]:
    return {
        "toolCallId": call_id,
        **_tool_call_fields(name, arguments),
        "status": "completed",
        "confirmed": "not-needed",
        **_tool_result(name, output),
    }


def _running_tool_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "toolCallId": call_id,
        **_tool_call_fields(name, arguments),
        "status": "running",
        "confirmed": "not-needed",
    }


def _cancelled_tool_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "toolCallId": call_id,
        **_tool_call_fields(name, arguments),
        "status": "cancelled",
        "reason": "skipped",
    }


def elicitation_fields(params: dict[str, Any]) -> dict[str, Any]:
    """Describe an Omnigent approval prompt as AHP tool-call fields.

    :param params: The ``params`` of a ``response.elicitation_request`` event,
        e.g. ``{"message": "Run rm -rf build?", "policy_name": "shell"}``.
    :returns: ``toolName``, ``displayName``, ``invocationMessage`` and friends.
    """
    message = str(params.get("message") or "Approval needed")
    title = str(params.get("policy_name") or "Approval")
    fields: dict[str, Any] = {
        "toolName": "approval",
        "displayName": title,
        "invocationMessage": message,
        "confirmationTitle": message,
    }
    preview = params.get("content_preview") or params.get("url")
    if preview:
        fields["toolInput"] = _truncate(str(preview))
    return fields


def pending_confirmation_tool_call(elicitation_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """Build the pending-confirmation tool call state for an approval prompt."""
    return {
        "toolCallId": ELICITATION_TOOL_PREFIX + elicitation_id,
        **elicitation_fields(params),
        "status": "pending-confirmation",
    }


@dataclass
class _ToolCall:
    name: str
    done: bool = False


@dataclass
class TurnSeed:
    """What a live translator must know about the turn already in a snapshot.

    :param turn_id: The active turn's id, e.g. ``"msg_123"``.
    :param started_monotonic: ``time.monotonic()`` when the turn started, as
        far as this process knows.
    :param message_texts: Text already shown per assistant message id.
    :param tool_calls: Tool calls already shown, by call id.
    :param elicitations: Approval prompts already shown, by elicitation id.
    """

    turn_id: str
    started_monotonic: float
    message_texts: dict[str, str] = field(default_factory=dict)
    tool_calls: dict[str, _ToolCall] = field(default_factory=dict)
    elicitations: set[str] = field(default_factory=set)


def _turn_parts(
    items: list[dict[str, Any]],
    *,
    active: bool,
    seed: TurnSeed | None,
) -> list[dict[str, Any]]:
    """Build the response parts of one turn from its non-user items."""
    parts: list[dict[str, Any]] = []
    tool_indexes: dict[str, int] = {}
    tool_args: dict[str, tuple[str, str]] = {}
    for item in items:
        item_type = item.get("type")
        item_id = str(item.get("id") or f"part_{len(parts)}")
        text = assistant_text(item)
        if text is not None:
            if text:
                parts.append({"kind": "markdown", "id": item_id, "content": text})
                if seed is not None:
                    seed.message_texts[item_id] = text
        elif item_type == "reasoning":
            reasoning = reasoning_text(item)
            if reasoning:
                parts.append({"kind": "reasoning", "id": item_id, "content": reasoning})
        elif item_type == "function_call":
            call_id = str(item.get("call_id") or item_id)
            name = str(item.get("name") or "tool")
            arguments = str(item.get("arguments") or "")
            tool_args[call_id] = (name, arguments)
            state = (
                _running_tool_call(call_id, name, arguments)
                if active
                else _cancelled_tool_call(call_id, name, arguments)
            )
            tool_indexes[call_id] = len(parts)
            parts.append({"kind": "toolCall", "toolCall": state})
            if seed is not None:
                seed.tool_calls[call_id] = _ToolCall(name=name)
        elif item_type == "function_call_output":
            call_id = str(item.get("call_id") or "")
            index = tool_indexes.get(call_id)
            if index is None:
                continue
            name, arguments = tool_args[call_id]
            parts[index] = {
                "kind": "toolCall",
                "toolCall": _completed_tool_call(
                    call_id, name, arguments, _tool_output_text(item)
                ),
            }
            if seed is not None:
                seed.tool_calls[call_id].done = True
    return parts


def build_turns(
    items: list[dict[str, Any]],
    *,
    active: bool,
    pending_elicitations: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, TurnSeed | None]:
    """Group session items into AHP turns.

    Each user message starts a turn whose id is the message's item id. Items
    before the first user message (an agent that speaks first) form a turn
    with an empty system message. When *active* is true the last turn is
    still running and is returned as the active turn instead.

    :param items: Session items, oldest first.
    :param active: Whether the session is running a turn now.
    :param pending_elicitations: ``response.elicitation_request`` event dicts
        still waiting on the user; shown as tool calls awaiting confirmation.
    :returns: ``(turns, active_turn, seed)``. ``seed`` describes the active
        turn for :class:`ChatTranslator`, or is ``None`` with no active turn.
    """
    groups: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for item in items:
        text = user_text(item)
        if text is not None:
            groups.append((item, []))
        elif groups:
            groups[-1][1].append(item)
        else:
            groups.append(
                (
                    {"id": f"start_{item.get('id', '0')}", "created_at": item.get("created_at")},
                    [item],
                )
            )

    prompts = pending_elicitations or []
    active = active or bool(prompts)
    turns: list[dict[str, Any]] = []
    active_turn: dict[str, Any] | None = None
    seed: TurnSeed | None = None
    for index, (head, rest) in enumerate(groups):
        is_active = active and index == len(groups) - 1
        turn_id = str(head["id"])
        text = user_text(head)
        message = (
            message_from_user_item(text)
            if text is not None
            else user_message("", "systemNotification")
        )
        started = iso_timestamp(head.get("created_at"))
        if is_active:
            seed = TurnSeed(turn_id=turn_id, started_monotonic=time.monotonic())
        parts = _turn_parts(rest, active=is_active, seed=seed if is_active else None)
        if text is None and not parts and not is_active:
            # Items before the first user message that show nothing (a system
            # prompt, say) would otherwise appear as an empty exchange.
            continue
        if is_active:
            for prompt in prompts:
                elicitation_id = str(prompt.get("elicitation_id") or "")
                if not elicitation_id:
                    continue
                params = prompt.get("params") if isinstance(prompt.get("params"), dict) else {}
                parts.append(
                    {
                        "kind": "toolCall",
                        "toolCall": pending_confirmation_tool_call(elicitation_id, params),
                    }
                )
                assert seed is not None
                seed.elicitations.add(elicitation_id)
            active_turn = {
                "id": turn_id,
                "startedAt": started,
                "message": message,
                "responseParts": parts,
            }
        else:
            turns.append(
                {
                    "id": turn_id,
                    "startedAt": started,
                    "message": message,
                    "responseParts": parts,
                    "state": "complete",
                }
            )
    if active and active_turn is None:
        # Running with no items yet: show an empty turn so live events have one.
        turn_id = f"turn_{int(time.time() * 1000)}"
        seed = TurnSeed(turn_id=turn_id, started_monotonic=time.monotonic())
        active_turn = {
            "id": turn_id,
            "startedAt": iso_timestamp(None),
            "message": user_message("", "systemNotification"),
            "responseParts": [],
        }
    return turns, active_turn, seed


class ChatTranslator:
    """Turn one session's live stream events into AHP actions.

    Actions are returned as ``(channel, action)`` pairs: chat actions on the
    session's chat URI and session actions on its session URI. The caller
    assigns ``serverSeq`` and sends them.

    :param session_channel: The session's AHP URI, e.g. ``"ahp-session:/conv_1"``.
    :param chat_channel: The session's chat URI, e.g. ``"ahp-chat:/conv_1"``.
    :param seed: The active turn already present in the client's snapshot.
    """

    def __init__(self, session_channel: str, chat_channel: str, seed: TurnSeed | None) -> None:
        self.session_channel = session_channel
        self.chat_channel = chat_channel
        self._turn: TurnSeed | None = seed
        self._reasoning_part: str | None = None
        #: Markdown part streamed from deltas that carry no message id, until
        #: the finished assistant message claims it.
        self._open_text_part: str | None = None
        self._part_counter = 0
        #: A turn the client started; its user message must not start another.
        self._client_turn_pending = False
        #: User message ids already handled, so one announced twice shows once.
        self._seen_user_items: set[str] = set()
        self._errored = False
        #: Activity text last sent to the client, e.g. ``"Running sys_os_shell"``.
        self._activity: str | None = None

    @property
    def active_turn_id(self) -> str | None:
        """The id of the running turn, or ``None`` when idle."""
        return self._turn.turn_id if self._turn is not None else None

    def status(self) -> int:
        """The chat's ``SessionStatus`` activity flags as the client sees them."""
        if self._turn is not None:
            return int(
                SessionStatus.INPUT_NEEDED
                if self._turn.elicitations
                else SessionStatus.IN_PROGRESS
            )
        return int(SessionStatus.ERROR if self._errored else SessionStatus.IDLE)

    def pending_elicitations(self) -> set[str]:
        """Ids of approval prompts shown and not yet answered."""
        return set(self._turn.elicitations) if self._turn is not None else set()

    def mark_shown(self, item_ids: Iterable[str]) -> None:
        """Record user messages the client already has, e.g. from the snapshot.

        :param item_ids: Their item ids, e.g. ``["msg_1"]``.
        """
        self._seen_user_items.update(item_ids)

    def client_started_turn(self, turn_id: str) -> None:
        """Record a turn the client started with ``chat/turnStarted``.

        The connection echoes the client's own action; this only makes the
        translator treat the matching user message as already shown.

        :param turn_id: The client's turn id.
        """
        self._turn = TurnSeed(turn_id=turn_id, started_monotonic=time.monotonic())
        self._reasoning_part = None
        self._open_text_part = None
        self._client_turn_pending = True
        self._errored = False

    def _chat(self, action: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return (self.chat_channel, action)

    def _duration(self) -> int:
        if self._turn is None:
            return 0
        return max(0, int((time.monotonic() - self._turn.started_monotonic) * 1000))

    def _next_part_id(self, prefix: str) -> str:
        self._part_counter += 1
        return f"{prefix}_{self._part_counter}"

    def _start_turn(
        self, turn_id: str, message: dict[str, Any]
    ) -> list[tuple[str, dict[str, Any]]]:
        self._turn = TurnSeed(turn_id=turn_id, started_monotonic=time.monotonic())
        self._reasoning_part = None
        self._open_text_part = None
        self._errored = False
        return [
            self._chat(
                {
                    "type": "chat/turnStarted",
                    "turnId": turn_id,
                    "startedAt": iso_timestamp(None),
                    "message": message,
                }
            )
        ]

    def _ensure_turn(self) -> list[tuple[str, dict[str, Any]]]:
        if self._turn is not None:
            return []
        return self._start_turn(self._next_part_id("turn"), user_message("", "systemNotification"))

    def _end_turn(self, action: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        if self._turn is None:
            return []
        actions: list[tuple[str, dict[str, Any]]] = [
            (self.session_channel, {"type": "session/inputNeededRemoved", "id": elicitation_id})
            for elicitation_id in sorted(self._turn.elicitations)
        ]
        actions.append(
            self._chat({**action, "turnId": self._turn.turn_id, "duration": self._duration()})
        )
        self._turn = None
        self._reasoning_part = None
        self._open_text_part = None
        self._client_turn_pending = False
        return actions

    def turn_cancelled(self) -> list[tuple[str, dict[str, Any]]]:
        """End the running turn as cancelled."""
        return self._with_activity(self._end_turn({"type": "chat/turnCancelled"}))

    def client_cancelled_turn(self) -> list[tuple[str, dict[str, Any]]]:
        """Forget the running turn after echoing the client's ``chat/turnCancelled``.

        :returns: Actions that clear the turn's open input requests.
        """
        actions = self._end_turn({"type": "chat/turnCancelled"})
        return self._with_activity(
            [entry for entry in actions if entry[1]["type"] != "chat/turnCancelled"]
        )

    def on_event(self, event: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Translate one stream event.

        :param event: A session stream event dict, e.g.
            ``{"type": "response.output_text.delta", "delta": "Hi", "message_id": "msg_1"}``.
        :returns: ``(channel, action)`` pairs to send, possibly empty.
        """
        return self._with_activity(self._translate(event))

    def _current_activity(self) -> str | None:
        """What the running turn is doing, in a few words; ``None`` when idle or writing."""
        if self._turn is None:
            return None
        if self._turn.elicitations:
            return "Waiting for approval"
        running = [name for name, call in self._turn.tool_calls.items() if not call.done]
        if running:
            call = self._turn.tool_calls[running[-1]]
            return f"Running {_tool_call_fields(call.name, '')['displayName']}"
        if self._reasoning_part is not None:
            return "Thinking"
        return None

    def _with_activity(
        self, actions: list[tuple[str, dict[str, Any]]]
    ) -> list[tuple[str, dict[str, Any]]]:
        """Append activity updates for the chat and its session when the activity changed."""
        activity = self._current_activity()
        if activity == self._activity:
            return actions
        self._activity = activity
        chat_action: dict[str, Any] = {"type": "chat/activityChanged"}
        session_action: dict[str, Any] = {"type": "session/activityChanged"}
        if activity is not None:
            chat_action["activity"] = activity
            session_action["activity"] = activity
        return [*actions, self._chat(chat_action), (self.session_channel, session_action)]

    def _on_completed(self, event: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Report the finished response's token usage on the running turn."""
        response = event.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if self._turn is None or not isinstance(usage, dict):
            return []
        info: dict[str, Any] = {}
        for source, target in (
            ("input_tokens", "inputTokens"),
            ("output_tokens", "outputTokens"),
            ("cache_read_input_tokens", "cacheReadTokens"),
        ):
            value = usage.get(source)
            if isinstance(value, int):
                info[target] = value
        model = usage.get("model")
        if isinstance(model, str) and model:
            info["model"] = model
        if not info:
            return []
        return [self._chat({"type": "chat/usage", "turnId": self._turn.turn_id, "usage": info})]

    def _translate(self, event: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        event_type = event.get("type")
        if event_type == "response.output_item.done":
            item = event.get("item")
            return self._on_item(item) if isinstance(item, dict) else []
        if event_type == "session.input.consumed":
            item = consumed_item(event)
            return self._on_item(item) if item is not None else []
        if event_type == "response.output_text.delta":
            message_id = event.get("message_id")
            return self._on_text_delta(
                str(message_id) if message_id else None, str(event.get("delta") or "")
            )
        if event_type in (
            "response.reasoning_text.delta",
            "response.reasoning_summary_text.delta",
        ):
            return self._on_reasoning_delta(str(event.get("delta") or ""))
        if event_type == "response.elicitation_request":
            return self._on_elicitation(event)
        if event_type == "response.elicitation_resolved":
            return self._on_elicitation_resolved(
                str(event.get("elicitation_id") or ""), event.get("action")
            )
        if event_type == "response.completed":
            return self._on_completed(event)
        if event_type == "session.status":
            return self._on_status(event)
        if event_type == "session.interrupted":
            return self.turn_cancelled()
        if event_type == "session.title":
            return [
                (
                    self.session_channel,
                    {"type": "session/titleChanged", "title": str(event.get("title") or "")},
                )
            ]
        return []

    def _on_item(self, item: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        text = user_text(item)
        if text is not None:
            item_id = item.get("id")
            if self._turn is not None and item_id == self._turn.turn_id:
                return []
            if isinstance(item_id, str):
                if item_id in self._seen_user_items:
                    return []
                self._seen_user_items.add(item_id)
            note = system_note(text)
            if note and self._turn is not None:
                # A note written while a turn runs, e.g. the model change
                # applied for the message just sent, belongs to that turn.
                return [
                    self._chat(
                        {
                            "type": "chat/responsePart",
                            "turnId": self._turn.turn_id,
                            "part": {"kind": "systemNotification", "content": note},
                        }
                    )
                ]
            if self._client_turn_pending:
                self._client_turn_pending = False
                return []
            actions = self._end_turn({"type": "chat/turnComplete"})
            return actions + self._start_turn(
                str(item.get("id") or self._next_part_id("turn")), message_from_user_item(text)
            )
        actions = self._ensure_turn()
        assert self._turn is not None
        item_type = item.get("type")
        reply = assistant_text(item)
        if reply is not None:
            message_id = str(item.get("id") or self._next_part_id("text"))
            shown = self._turn.message_texts.get(message_id)
            if shown is None and self._open_text_part is not None:
                # The deltas streamed this message without naming it: finish
                # that part instead of showing the reply a second time.
                open_part = self._open_text_part
                self._open_text_part = None
                streamed = self._turn.message_texts.get(open_part, "")
                self._turn.message_texts[message_id] = reply
                if reply.startswith(streamed) and len(reply) > len(streamed):
                    actions.extend(self._on_text_delta(open_part, reply[len(streamed) :]))
                return actions
            if shown is None:
                if reply:
                    self._turn.message_texts[message_id] = reply
                    actions.append(
                        self._chat(
                            {
                                "type": "chat/responsePart",
                                "turnId": self._turn.turn_id,
                                "part": {"kind": "markdown", "id": message_id, "content": reply},
                            }
                        )
                    )
            elif reply.startswith(shown) and len(reply) > len(shown):
                # Deltas we missed before the item finished: append the rest.
                actions.extend(self._on_text_delta(message_id, reply[len(shown) :]))
            return actions
        if item_type in ("reasoning", "function_call"):
            self._open_text_part = None
        if item_type == "reasoning":
            if self._reasoning_part is None:
                text = reasoning_text(item)
                if text:
                    actions.append(
                        self._chat(
                            {
                                "type": "chat/responsePart",
                                "turnId": self._turn.turn_id,
                                "part": {
                                    "kind": "reasoning",
                                    "id": str(item.get("id") or self._next_part_id("reasoning")),
                                    "content": text,
                                },
                            }
                        )
                    )
            self._reasoning_part = None
            return actions
        if item_type == "function_call":
            call_id = str(item.get("call_id") or item.get("id") or self._next_part_id("call"))
            if call_id in self._turn.tool_calls:
                return actions
            name = str(item.get("name") or "tool")
            arguments = str(item.get("arguments") or "")
            self._turn.tool_calls[call_id] = _ToolCall(name=name)
            self._reasoning_part = None
            fields = _tool_call_fields(name, arguments)
            actions.append(
                self._chat(
                    {
                        "type": "chat/toolCallStart",
                        "turnId": self._turn.turn_id,
                        "toolCallId": call_id,
                        "toolName": fields["toolName"],
                        "displayName": fields["displayName"],
                    }
                )
            )
            ready: dict[str, Any] = {
                "type": "chat/toolCallReady",
                "turnId": self._turn.turn_id,
                "toolCallId": call_id,
                "invocationMessage": fields["invocationMessage"],
                "confirmed": "not-needed",
            }
            if "toolInput" in fields:
                ready["toolInput"] = fields["toolInput"]
            actions.append(self._chat(ready))
            return actions
        if item_type == "function_call_output":
            call_id = str(item.get("call_id") or "")
            call = self._turn.tool_calls.get(call_id)
            if call is None or call.done:
                return actions
            call.done = True
            actions.append(
                self._chat(
                    {
                        "type": "chat/toolCallComplete",
                        "turnId": self._turn.turn_id,
                        "toolCallId": call_id,
                        "result": _tool_result(call.name, _tool_output_text(item)),
                    }
                )
            )
        return actions

    def _on_text_delta(
        self, message_id: str | None, delta: str
    ) -> list[tuple[str, dict[str, Any]]]:
        if not delta:
            return []
        actions = self._ensure_turn()
        assert self._turn is not None
        self._reasoning_part = None
        if message_id is None:
            if self._open_text_part is None:
                self._open_text_part = self._next_part_id("text")
            message_id = self._open_text_part
        shown = self._turn.message_texts.get(message_id)
        if shown is None:
            self._turn.message_texts[message_id] = delta
            actions.append(
                self._chat(
                    {
                        "type": "chat/responsePart",
                        "turnId": self._turn.turn_id,
                        "part": {"kind": "markdown", "id": message_id, "content": delta},
                    }
                )
            )
        else:
            self._turn.message_texts[message_id] = shown + delta
            actions.append(
                self._chat(
                    {
                        "type": "chat/delta",
                        "turnId": self._turn.turn_id,
                        "partId": message_id,
                        "content": delta,
                    }
                )
            )
        return actions

    def _on_reasoning_delta(self, delta: str) -> list[tuple[str, dict[str, Any]]]:
        if not delta:
            return []
        actions = self._ensure_turn()
        assert self._turn is not None
        if self._reasoning_part is None:
            self._reasoning_part = self._next_part_id("reasoning")
            actions.append(
                self._chat(
                    {
                        "type": "chat/responsePart",
                        "turnId": self._turn.turn_id,
                        "part": {
                            "kind": "reasoning",
                            "id": self._reasoning_part,
                            "content": delta,
                        },
                    }
                )
            )
        else:
            actions.append(
                self._chat(
                    {
                        "type": "chat/reasoning",
                        "turnId": self._turn.turn_id,
                        "partId": self._reasoning_part,
                        "content": delta,
                    }
                )
            )
        return actions

    def _on_elicitation(self, event: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        elicitation_id = str(event.get("elicitation_id") or "")
        params = event.get("params") if isinstance(event.get("params"), dict) else {}
        if not elicitation_id:
            return []
        actions = self._ensure_turn()
        assert self._turn is not None
        if elicitation_id in self._turn.elicitations:
            return actions
        self._turn.elicitations.add(elicitation_id)
        tool_call_id = ELICITATION_TOOL_PREFIX + elicitation_id
        fields = elicitation_fields(params)
        actions.append(
            self._chat(
                {
                    "type": "chat/toolCallStart",
                    "turnId": self._turn.turn_id,
                    "toolCallId": tool_call_id,
                    "toolName": fields["toolName"],
                    "displayName": fields["displayName"],
                }
            )
        )
        ready = {
            "type": "chat/toolCallReady",
            "turnId": self._turn.turn_id,
            "toolCallId": tool_call_id,
            **{
                key: value
                for key, value in fields.items()
                if key not in ("toolName", "displayName")
            },
        }
        actions.append(self._chat(ready))
        actions.append(
            (
                self.session_channel,
                {
                    "type": "session/inputNeededSet",
                    "request": {
                        "id": elicitation_id,
                        "chat": self.chat_channel,
                        "kind": "toolConfirmation",
                        "turnId": self._turn.turn_id,
                        "toolCall": pending_confirmation_tool_call(elicitation_id, params),
                    },
                },
            )
        )
        return actions

    def answer_elicitation(
        self, elicitation_id: str, approved: bool
    ) -> list[tuple[str, dict[str, Any]]]:
        """Actions that follow a client's accepted ``chat/toolCallConfirmed``.

        The client's confirmation is echoed by the connection. This completes an
        approved prompt's tool call and clears the session's input request.

        :param elicitation_id: The prompt's id, e.g. ``"elicit_1"``.
        :param approved: Whether the client approved it.
        :returns: ``(channel, action)`` pairs to send after the echo.
        """
        if self._turn is None or elicitation_id not in self._turn.elicitations:
            return []
        self._turn.elicitations.discard(elicitation_id)
        actions: list[tuple[str, dict[str, Any]]] = []
        if approved:
            actions.append(
                self._chat(
                    {
                        "type": "chat/toolCallComplete",
                        "turnId": self._turn.turn_id,
                        "toolCallId": ELICITATION_TOOL_PREFIX + elicitation_id,
                        "result": {"success": True, "pastTenseMessage": "Approved"},
                    }
                )
            )
        actions.append(
            (self.session_channel, {"type": "session/inputNeededRemoved", "id": elicitation_id})
        )
        return self._with_activity(actions)

    def _on_elicitation_resolved(
        self, elicitation_id: str, action: object
    ) -> list[tuple[str, dict[str, Any]]]:
        if self._turn is None or elicitation_id not in self._turn.elicitations:
            return []
        approved = action == "accept"
        tool_call_id = ELICITATION_TOOL_PREFIX + elicitation_id
        confirmed: dict[str, Any] = {
            "type": "chat/toolCallConfirmed",
            "turnId": self._turn.turn_id,
            "toolCallId": tool_call_id,
        }
        if approved:
            confirmed.update({"approved": True, "confirmed": "user-action"})
        else:
            confirmed.update({"approved": False, "reason": "denied"})
        return [self._chat(confirmed), *self.answer_elicitation(elicitation_id, approved)]

    def _on_status(self, event: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        status = event.get("status")
        if status == "idle":
            return self._end_turn({"type": "chat/turnComplete"})
        if status == "failed":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            message = str(error.get("message") or "The session failed")
            self._errored = self._turn is not None
            return self._end_turn(
                {
                    "type": "chat/error",
                    "part": {
                        "kind": "error",
                        "error": {
                            "errorType": str(error.get("code") or "failed"),
                            "message": message,
                        },
                    },
                }
            )
        return []
