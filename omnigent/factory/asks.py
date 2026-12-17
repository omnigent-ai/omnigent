"""Asks: a ticket's ``needs-human`` label, who it's routed to, and when it's answered.

Raising an ask (adding ``needs-human``, or changing its value) records an ``ask``
event naming the people it's routed to. Routing follows what the ticket still owes:

- an outside contribution owed ``owner-ok`` waits on the owner;
- a ``risk`` ticket owed ``risk-ok``, or another requester's feature owed
  ``product-ok``, waits on the owner and the project's Managers;
- anything else is a question, for the people it ``@``-mentions, else the ticket's
  requester, else the owner.

A person who raises an ask is asking someone else, so it's never routed to them and
their own replies don't answer it. Otherwise the owner, a routed person, or for a
sign-off ask any Manager, answers it with a comment, or by adding the last sign-off
it waits on; either removes ``needs-human`` in the same write.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from omnigent.factory.access import FactoryCaller
from omnigent.factory.mentions import mentioned_people
from omnigent.factory.sign_off_config import (
    default_sign_offs,
    may_give,
    sign_off_list,
)
from omnigent.factory.signoffs import (
    NEEDS_HUMAN_LABEL,
    PRODUCT_OK_LABEL,
    RISK_OK_LABEL,
    label_values,
    pending_sign_offs,
    sign_off_policy,
)
from omnigent.factory.ticket_store import TicketEvent
from omnigent.server.auth import LEVEL_MANAGE

ASK_EVENT = "ask"
QUESTION = "question"
#: Most responders, excluding the owner for sign-off asks.
ASK_RESPONDERS_MAX = 20
#: Most grants read to find who an ask can be routed to.
ASK_MEMBERS_MAX = 200
#: Longest stored question, in code points. web/src/lib/ticketUpdateMessage.ts assumes it.
ASK_QUESTION_MAX_CHARS = 500
_ASKS_FOR_PRODUCT_OK = re.compile(r"product[\s-]*ok|product\s+(?:approv|sign[\s-]*off)", re.I)


def needs_human(labels: Iterable[Mapping[str, Any]]) -> str | None:
    """The ``needs-human`` label's value (``""`` when bare), or ``None`` without one."""
    return label_values(labels).get(NEEDS_HUMAN_LABEL)


def raises_ask(before: Iterable[Mapping[str, Any]], after: Iterable[Mapping[str, Any]]) -> bool:
    """Whether changing labels from *before* to *after* raises a new ask."""
    raised = needs_human(after)
    return raised is not None and raised != needs_human(before)


@dataclass(frozen=True)
class Ask:
    """An open ask: why it was raised, who it's routed to, and its question.

    :param reason: ``question``, or the sign-off it waits on.
    :param position: Where its ``ask`` event sits in the ticket's activity.
    :param asker: The person who raised it, or ``None`` for an agent.
    """

    reason: str
    responders: tuple[str, ...]
    question: str | None
    position: int | None = None
    raised_at: int | None = None
    asker: str | None = None
    raised_by_session_id: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "responders": list(self.responders),
            "question": self.question,
        }

    def view(self) -> dict[str, Any]:
        return {
            **self.payload(),
            "position": self.position,
            "raised_at": self.raised_at,
            "raised_by_user_id": self.asker,
            "raised_by_session_id": self.raised_by_session_id,
        }

    @classmethod
    def from_event(cls, event: TicketEvent) -> Ask:
        responders = event.payload.get("responders")
        question = event.payload.get("question")
        by_person = event.actor.session_id is None
        return cls(
            reason=str(event.payload.get("reason") or QUESTION),
            responders=tuple(str(user) for user in responders if isinstance(user, str))
            if isinstance(responders, list)
            else (),
            question=question if isinstance(question, str) else None,
            position=event.position,
            raised_at=event.created_at,
            asker=event.actor.user_id if by_person else None,
            raised_by_session_id=event.actor.session_id,
        )


def normalize_question(question: str | None) -> str | None:
    """Trim an ask question to its stored limit, using None for empty text."""
    text = (question or "").strip()
    return text[:ASK_QUESTION_MAX_CHARS] or None


def route_ask(
    labels: Sequence[Mapping[str, Any]],
    *,
    requested_by: str | None,
    owner: str | None,
    members: Mapping[str, int],
    asker: str | None,
    question: str | None,
    roles: Iterable[str] = (),
    settings: Mapping[str, Any] | None = None,
) -> Ask:
    """The ask a ticket with *labels* raises, routed among *members* (user to level).

    :param asker: The person raising it, or ``None`` for an agent.
    :param question: What it asks: the comment that raises it, else the label's value.
    :param roles: The project's role names, which an ``@`` mention of names a role.
    """
    settings = sign_off_policy(settings)
    pending = pending_sign_offs(labels, requested_by=requested_by, owner=owner, settings=settings)
    text = normalize_question(question)
    # The owner is a member at MANAGE, so leads this list too.
    entries = {entry.id: entry for entry in sign_off_list(settings)}
    text_for_match = f"{text or ''} {needs_human(labels) or ''}".casefold()
    unrelated = (
        bool(pending)
        and asker is None
        and text is not None
        and not any(
            re.search(r"(?<!\w)" + re.escape(key.casefold()) + r"(?!\w)", text_for_match)
            or re.search(
                r"(?<!\w)" + re.escape(entries[key].name.casefold()) + r"(?!\w)", text_for_match
            )
            or (key == PRODUCT_OK_LABEL and _ASKS_FOR_PRODUCT_OK.search(text_for_match))
            for key in pending
        )
    )
    obligated = any(
        entries[key].required_when_label is not None
        or entries[key].required_for_outside_requesters
        for key in pending
    )
    unrelated = unrelated and not obligated
    custom = not default_sign_offs(settings)
    if not custom:
        unrelated = (
            pending == [PRODUCT_OK_LABEL]
            and asker is None
            and text is not None
            and not _ASKS_FOR_PRODUCT_OK.search(f"{text} {needs_human(labels) or ''}")
        )
    ordered = sorted(
        pending,
        key=lambda key: (
            not entries[key].required_for_outside_requesters,
            key != PRODUCT_OK_LABEL if not custom else False,
        ),
    )
    if ordered and not unrelated:
        reason = ordered[0]
        entry = entries[reason]
        routed = [
            owner,
            *sorted(
                (
                    user
                    for user, level in members.items()
                    if may_give(entry, owner=user == owner, user_id=user, level=level)
                ),
                key=lambda user: (user not in entry.givers.people, user),
            ),
        ]
    else:
        reason = QUESTION
        others = [user for user in members if user != asker]
        named = mentioned_people(text or "", others, roles=roles)
        if named:
            routed = list(named)
        elif requested_by in members and requested_by != asker:
            routed = [requested_by]
        else:
            routed = [owner]
    responders = [user for user in dict.fromkeys(routed) if user is not None and user != asker]
    limit = ASK_RESPONDERS_MAX + (reason != QUESTION and owner in responders)
    return Ask(reason, tuple(responders[:limit]), text, asker=asker)


def answers(caller: FactoryCaller, ask: Ask, *, settings: Mapping[str, Any] | None = None) -> bool:
    """Whether *caller*'s comment or sign-off answers *ask*."""
    if caller.source_session_id is not None:
        return False
    if ask.asker is not None and caller.user_id == ask.asker:
        return False
    if default_sign_offs(sign_off_policy(settings)):
        return (
            caller.is_owner
            or caller.user_id in ask.responders
            or (ask.reason in (RISK_OK_LABEL, PRODUCT_OK_LABEL) and caller.level >= LEVEL_MANAGE)
        )
    entry = next(
        (entry for entry in sign_off_list(sign_off_policy(settings)) if entry.id == ask.reason),
        None,
    )
    if entry is not None:
        return may_give(
            entry, owner=caller.is_owner, user_id=caller.principal_id, level=caller.level
        )
    return caller.is_owner or caller.user_id in ask.responders


def open_ask(
    labels: Sequence[Mapping[str, Any]],
    latest: TicketEvent | None,
    *,
    requested_by: str | None,
    owner: str | None,
    settings: Mapping[str, Any] | None = None,
) -> Ask | None:
    """The ticket's open ask: its latest ``ask`` event while ``needs-human`` is set.

    A ticket that has the label but no ``ask`` event, from before asks were
    recorded, is treated as routed to the owner, or for a sign-off to its Managers.
    """
    if needs_human(labels) is None:
        return None
    if latest is not None:
        return Ask.from_event(latest)
    pending = pending_sign_offs(labels, requested_by=requested_by, owner=owner, settings=settings)
    reason = next(
        (
            key
            for key in pending
            if not default_sign_offs(sign_off_policy(settings))
            or key in (PRODUCT_OK_LABEL, RISK_OK_LABEL)
        ),
        QUESTION,
    )
    return Ask(reason, (owner,) if owner else (), needs_human(labels) or None)


def without_needs_human(labels: Iterable[Mapping[str, str]]) -> list[dict[str, str]]:
    return [dict(label) for label in labels if label.get("key") != NEEDS_HUMAN_LABEL]
