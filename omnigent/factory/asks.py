"""Asks: a ticket's ``needs-human`` label, who it's routed to, and when it's answered.

Raising an ask (adding ``needs-human``, or changing its value) records an ``ask``
event naming the people it's routed to. Routing follows what the ticket still owes:

- an outside contribution owed ``owner-ok`` waits on the owner;
- a ``risk`` ticket owed ``risk-ok``, or another requester's feature owed
  ``product-ok``, waits on the owner and the project's Managers;
- Technical review waits on the owner for an agent's ask without choices;
  named people provide context and cannot answer it;
  a person's own ask is a question;
- anything else is a question, for the people it ``@``-mentions, else the ticket's
  requester, else the owner.

A person who raises an ask is asking someone else, so it's never routed to them and
their own replies don't answer it. Otherwise the owner, a routed person, or for a
sign-off ask any Manager, answers it with a comment, or by adding the last sign-off
it waits on; either removes ``needs-human`` in the same write. For Technical review,
a named non-owner's comment leaves the ask open.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.mentions import mentioned_people
from omnigent.factory.signoffs import (
    APPROVED_LABEL,
    NEEDS_HUMAN_LABEL,
    OWNER_OK_LABEL,
    PRODUCT_OK_LABEL,
    RISK_OK_LABEL,
    label_values,
    pending_sign_offs,
)
from omnigent.factory.ticket_outputs import pull_request_url
from omnigent.factory.ticket_store import TicketEvent
from omnigent.git_providers import resolve_pr_url
from omnigent.server.auth import LEVEL_MANAGE

ASK_EVENT = "ask"
QUESTION = "question"
#: Most people one ask is routed to.
ASK_RESPONDERS_MAX = 20
#: Most grants read to find who an ask can be routed to.
ASK_MEMBERS_MAX = 200
#: Longest stored question, in code points. web/src/lib/ticketUpdateMessage.ts assumes it.
ASK_QUESTION_MAX_CHARS = 500
ASK_OPTIONS_MAX = 6
ASK_OPTION_MAX_CHARS = 120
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
    options: tuple[str, ...] = ()

    def payload(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "responders": list(self.responders),
            "question": self.question,
            "options": list(self.options),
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
        options = event.payload.get("options")
        by_person = event.actor.session_id is None
        return cls(
            reason=str(event.payload.get("reason") or QUESTION),
            responders=tuple(str(user) for user in responders if isinstance(user, str))
            if isinstance(responders, list)
            else (),
            question=question if isinstance(question, str) else None,
            options=tuple(option for option in options if isinstance(option, str))
            if isinstance(options, list)
            else (),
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
    stage_id: str,
    previous_stage_id: str | None = None,
    members: Mapping[str, int],
    asker: str | None,
    question: str | None,
    choice_question: bool = False,
    roles: Iterable[str] = (),
    settings: Mapping[str, Any] | None = None,
) -> Ask:
    """The ask a ticket with *labels* raises, routed among *members* (user to level).

    :param asker: The person raising it, or ``None`` for an agent.
    :param question: What it asks: the comment that raises it, else the label's value.
    :param choice_question: Whether the write supplies answer choices.
    :param roles: The project's role names, which an ``@`` mention of names a role.
    """
    pending = pending_sign_offs(
        labels,
        requested_by=requested_by,
        owner=owner,
        stage_id=stage_id,
        previous_stage_id=previous_stage_id,
        agent_ask=asker is None,
        settings=settings,
    )
    text = normalize_question(question)
    # The owner is a member at MANAGE, so leads this list too.
    managers = [user for user, level in members.items() if level >= LEVEL_MANAGE]
    # When only product approval is owed, an unrelated agent question stays a question.
    product_question = (
        [key for key in pending if key != APPROVED_LABEL] == [PRODUCT_OK_LABEL]
        and asker is None
        and text is not None
        and not _ASKS_FOR_PRODUCT_OK.search(f"{text} {needs_human(labels) or ''}")
    )
    others = [user for user in members if user != asker]
    named = mentioned_people(text or "", others, roles=roles)
    lone_approval = pending == [APPROVED_LABEL]
    if OWNER_OK_LABEL in pending:
        reason, routed = OWNER_OK_LABEL, [owner]
    elif lone_approval and asker is None and not choice_question:
        reason, routed = APPROVED_LABEL, [owner, *named]
    elif pending and not product_question and not lone_approval:
        reason = PRODUCT_OK_LABEL if PRODUCT_OK_LABEL in pending else RISK_OK_LABEL
        routed = [owner, *sorted(managers)]
    else:
        reason = QUESTION
        if named:
            routed = list(named)
        elif requested_by in members and requested_by != asker:
            routed = [requested_by]
        else:
            routed = [owner]
    responders = [user for user in dict.fromkeys(routed) if user is not None and user != asker]
    return Ask(reason, tuple(responders[:ASK_RESPONDERS_MAX]), text, asker=asker)


def answers(caller: FactoryCaller, ask: Ask) -> bool:
    """Whether *caller*'s comment or sign-off answers *ask*."""
    if caller.source_session_id is not None:
        return False
    if ask.asker is not None and caller.user_id == ask.asker:
        return False
    if ask.reason == APPROVED_LABEL:
        return caller.is_owner
    if caller.is_owner or caller.user_id in ask.responders:
        return True
    sign_off = ask.reason in (RISK_OK_LABEL, PRODUCT_OK_LABEL)
    return sign_off and caller.level >= LEVEL_MANAGE


def open_ask(
    labels: Sequence[Mapping[str, Any]],
    latest: TicketEvent | None,
    *,
    requested_by: str | None,
    owner: str | None,
    stage_id: str,
    previous_stage_id: str | None = None,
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
    pending = pending_sign_offs(
        labels,
        requested_by=requested_by,
        owner=owner,
        stage_id=stage_id,
        previous_stage_id=previous_stage_id,
        settings=settings,
    )
    reason = next(
        (
            key
            for key in pending
            if key in (OWNER_OK_LABEL, PRODUCT_OK_LABEL, RISK_OK_LABEL, APPROVED_LABEL)
        ),
        QUESTION,
    )
    return Ask(reason, (owner,) if owner else (), needs_human(labels) or None)


def without_needs_human(labels: Iterable[Mapping[str, str]]) -> list[dict[str, str]]:
    return [dict(label) for label in labels if label.get("key") != NEEDS_HUMAN_LABEL]


def is_merge_ask_for(ask: Ask, url: str, *, linked_urls: Sequence[str] = ()) -> bool:
    """Match an explicit merge request; bare numbers need an unambiguous repository."""
    reference = resolve_pr_url(url)
    if ask.reason != QUESTION or ask.options or not ask.question or reference is None:
        return False
    mentioned_urls = []
    for candidate in re.findall(r"""https?://[^\s<>`()\[\]"']+""", ask.question, re.I):
        try:
            mentioned_urls.append(pull_request_url(candidate.rstrip(".,;!?")))
        except OmnigentError:
            continue
    mentioned_numbers = re.findall(r"(?:([\w.-]+/[\w.-]+)\s*)?#([1-9][0-9]*)\b", ask.question)
    if any(mentioned.lower() != reference.url.lower() for mentioned in mentioned_urls) or any(
        (mentioned_repository and mentioned_repository.lower() != reference.repository.lower())
        or mentioned_number != str(reference.number)
        for mentioned_repository, mentioned_number in mentioned_numbers
    ):
        return False
    repository = re.escape(reference.repository)
    number = re.escape(str(reference.number))
    targets = [
        re.escape(reference.url) + r"(?=$|[\s)>`.,!?])",
        rf"{repository}\s*#{number}\b",
        rf"#{number}\s+(?:in|for|from)\s+{repository}(?![\w/.-])",
    ]
    if linked_urls and all(
        (linked := resolve_pr_url(link)) is not None
        and linked.host == reference.host
        and linked.repository.lower() == reference.repository.lower()
        for link in linked_urls
    ):
        targets.append(rf"#{number}(?=[\s?.!`>)]*$)")
    request = (
        r"(?:^|\n)\s*(?:@\S+\s+)?"
        r"(?:please\s+|(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
        r"merge\s+(?:(?:the|this|that|pr|pull\s+request)\s+)*[<`]*"
    )
    return re.search(request + "(?:" + "|".join(targets) + ")", ask.question, re.I) is not None
