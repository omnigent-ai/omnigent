"""What Otto says to the person in chat, and the cards it proposes.

``tell_person`` is the only way a background turn speaks in the chat. It writes one assistant
message in Otto's own session, with a receipt block per reference. ``assistant_propose`` renders
a card and has no side effect. Its links must be paths inside Omnigent; any other link is dropped.
A "you do it" card may also carry one person-only action (``do``). The person's browser runs it,
as the person; Otto only drafts it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from omnigent.db.utils import generate_task_id
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.signoffs import GATE_LABELS
from omnigent.server.assistant_sessions import ASSISTANT_AGENT_NAME, ASSISTANT_TELL_ORIGIN
from omnigent.server.assistant_settings import (
    in_app_href,
    reject_unknown_fields,
    require_object,
)

TELL_TEXT_MAX_CHARS = 4_000
TELL_REFS_MAX = 10
TELL_DIRECTIONS = ("to", "from")
REF_LABEL_MAX_CHARS = 120
CARD_KINDS = ("ask_first", "you_do_it")
CARD_TITLE_MAX_CHARS = 160
CARD_FIELDS_MAX = 12
CARD_FIELD_LABEL_MAX_CHARS = 60
CARD_FIELD_VALUE_MAX_CHARS = 500
CARD_ACTIONS_MAX = 6
CARD_ACTION_LABEL_MAX_CHARS = 60
CARD_HREF_MAX_CHARS = 300
REQUESTED_BY_MAX_CHARS = 128
#: The person-only actions a "you do it" card can put in front of the person.
CARD_DO_ACTIONS = ("post_comment", "sign_off", "factory_on")
#: The sign-offs a card can offer: the labels that answer an ask routed to the person.
CARD_SIGN_OFF_LABELS = GATE_LABELS
#: A drafted comment fits either board's comment limit.
CARD_COMMENT_MAX_CHARS = 2_000
CARD_REFERENCE_MAX_CHARS = 200
_DO_FIELDS: dict[str, frozenset[str]] = {
    "post_comment": frozenset({"action", "project", "ticket", "text"}),
    "sign_off": frozenset({"action", "project", "ticket", "label"}),
    "factory_on": frozenset({"action", "project"}),
}


@dataclass(frozen=True)
class TellRef:
    """A reference receipt on Otto's message.

    :param mail_seq: The mailbox row this reply is about, marked told once the message is written.
    """

    direction: str
    label: str
    at: int | None
    mail_seq: int | None


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _text(value: object, name: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{name} must be a non-empty string")
    text = value.strip()
    if len(text) > max_chars:
        raise _invalid(f"{name} must be at most {max_chars} characters")
    return text


def _optional_count(value: object, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _invalid(f"{name} must be a whole number, 0 or more")
    return value


def _tell_ref(entry: object) -> TellRef:
    fields = require_object(entry, "Reference")
    reject_unknown_fields(fields, frozenset({"direction", "label", "at", "mail_seq"}), "Reference")
    direction = fields.get("direction")
    if direction not in TELL_DIRECTIONS:
        raise _invalid("direction must be to or from")
    return TellRef(
        direction=str(direction),
        label=_text(fields.get("label"), "label", REF_LABEL_MAX_CHARS),
        at=_optional_count(fields.get("at"), "at"),
        mail_seq=_optional_count(fields.get("mail_seq"), "mail_seq"),
    )


def validate_tell(body: object) -> tuple[str, list[TellRef]]:
    """The text and receipt references of a ``tell_person`` body.

    :raises OmnigentError: ``INVALID_INPUT`` for a bad field, an unknown one, or too many refs.
    """
    fields = require_object(body, "Message")
    reject_unknown_fields(fields, frozenset({"text", "refs"}), "Message")
    text = _text(fields.get("text"), "text", TELL_TEXT_MAX_CHARS)
    raw_refs = fields.get("refs")
    if raw_refs is None:
        return text, []
    if not isinstance(raw_refs, list) or len(raw_refs) > TELL_REFS_MAX:
        raise _invalid(f"refs must be a list of at most {TELL_REFS_MAX} references")
    return text, [_tell_ref(entry) for entry in raw_refs]


def tell_item(text: str, refs: list[TellRef]) -> NewConversationItem:
    """Otto's assistant message: its text, then a receipt block per reference.

    Its ``origin`` marks it as told, so the chat and the unread dot count it.
    """
    content: list[dict[str, Any]] = [{"type": "output_text", "text": text}]
    for ref in refs:
        receipt: dict[str, Any] = {
            "type": "receipt",
            "direction": ref.direction,
            "label": ref.label,
        }
        if ref.at is not None:
            receipt["at"] = ref.at
        content.append(receipt)
    return NewConversationItem(
        type="message",
        response_id=generate_task_id(),
        data=MessageData(
            role="assistant",
            agent=ASSISTANT_AGENT_NAME,
            content=content,
            origin=ASSISTANT_TELL_ORIGIN,
        ),
    )


def validate_card(body: object) -> dict[str, Any]:
    """A proposed card. Links that aren't paths inside Omnigent are dropped, and counted.

    :raises OmnigentError: ``INVALID_INPUT`` for a bad kind, title, field or action.
    """
    fields = require_object(body, "Card")
    reject_unknown_fields(
        fields, frozenset({"kind", "title", "fields", "requested_by", "actions", "do"}), "Card"
    )
    kind = fields.get("kind")
    if kind not in CARD_KINDS:
        raise _invalid("kind must be ask_first or you_do_it")
    person_action = fields.get("do")
    if person_action is not None and kind != "you_do_it":
        raise _invalid("Only a you_do_it card carries an action for the person")
    card_fields = _card_fields(fields.get("fields"))
    requested_by = fields.get("requested_by")
    if requested_by is not None:
        requested_by = _text(requested_by, "requested_by", REQUESTED_BY_MAX_CHARS)
    actions = _card_actions(fields.get("actions"))
    kept = [action for action in actions if in_app_href(action["href"])]
    return {
        "kind": kind,
        "title": _text(fields.get("title"), "title", CARD_TITLE_MAX_CHARS),
        "fields": card_fields,
        "requested_by": requested_by,
        "actions": [{"label": action["label"], "href": action["href"]} for action in kept],
        "dropped_actions": len(actions) - len(kept),
        "do": None if person_action is None else validate_card_action(person_action),
    }


def validate_card_action(value: object) -> dict[str, str]:
    """The person-only action a "you do it" card offers, with only its own fields.

    :raises OmnigentError: ``INVALID_INPUT`` for an unknown action, a missing or extra field, or
        a label that isn't a sign-off.
    """
    fields = require_object(value, "Action for the person")
    action = fields.get("action")
    if action not in CARD_DO_ACTIONS:
        raise _invalid(f"do.action must be one of {', '.join(CARD_DO_ACTIONS)}")
    reject_unknown_fields(fields, _DO_FIELDS[action], "Action for the person")
    result = {
        "action": str(action),
        "project": _text(fields.get("project"), "do.project", CARD_REFERENCE_MAX_CHARS),
    }
    if action in ("post_comment", "sign_off"):
        result["ticket"] = _text(fields.get("ticket"), "do.ticket", CARD_REFERENCE_MAX_CHARS)
    if action == "post_comment":
        result["text"] = _text(fields.get("text"), "do.text", CARD_COMMENT_MAX_CHARS)
    if action == "sign_off":
        label = fields.get("label")
        if label not in CARD_SIGN_OFF_LABELS:
            raise _invalid(f"do.label must be one of {', '.join(CARD_SIGN_OFF_LABELS)}")
        result["label"] = str(label)
    return result


def _card_fields(value: object) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > CARD_FIELDS_MAX:
        raise _invalid(f"fields must be a list of at most {CARD_FIELDS_MAX} entries")
    result = []
    for entry in value:
        entry_fields = require_object(entry, "Field")
        reject_unknown_fields(entry_fields, frozenset({"label", "value"}), "Field")
        result.append(
            {
                "label": _text(
                    entry_fields.get("label"), "field label", CARD_FIELD_LABEL_MAX_CHARS
                ),
                "value": _text(
                    entry_fields.get("value"), "field value", CARD_FIELD_VALUE_MAX_CHARS
                ),
            }
        )
    return result


def _card_actions(value: object) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > CARD_ACTIONS_MAX:
        raise _invalid(f"actions must be a list of at most {CARD_ACTIONS_MAX} entries")
    result = []
    for entry in value:
        entry_fields = require_object(entry, "Action")
        reject_unknown_fields(entry_fields, frozenset({"label", "href"}), "Action")
        href = entry_fields.get("href")
        if not isinstance(href, str) or len(href) > CARD_HREF_MAX_CHARS:
            raise _invalid(
                f"action href must be a string of at most {CARD_HREF_MAX_CHARS} characters"
            )
        result.append(
            {
                "label": _text(
                    entry_fields.get("label"), "action label", CARD_ACTION_LABEL_MAX_CHARS
                ),
                "href": href,
            }
        )
    return result
