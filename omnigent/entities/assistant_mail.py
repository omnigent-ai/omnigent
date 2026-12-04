"""Otto's mailbox: everything addressed to a person's assistant that isn't the person.

Agents' messages, the server's delivery notices for Otto's own sends, reminders,
nudges and the morning brief all become rows in one durable, per-owner mailbox.
Otto reads them with ``assistant_mail``; the server rings a hidden doorbell to
start a turn when there's something new. A row counts as delivered only once a
read returns it (``read_at``), never when a runner merely accepted the doorbell.
Otto's own sends are rows too (kind ``"sent"``), so a thread reads in one place.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

# What a row is. ``sent`` is Otto's own outgoing message and ``action`` something it did
# for the person, both kept for Activity; every other kind is mail for it.
MailKind = Literal["message", "notice", "reminder", "nudge", "brief", "sent", "action"]
INBOUND_KINDS: frozenset[str] = frozenset({"message", "notice", "reminder", "nudge", "brief"})

# Whether the assistant told the person about an inbound row; unset means pending.
ToldStatus = Literal["told", "not_told"]
TOLD_REASON_MAX_CHARS = 500

# Why the server wrote a delivery notice for one of Otto's sends.
NoticeReason = Literal["refused", "archived", "undelivered", "no_reply"]
NOTICE_REASONS: frozenset[str] = frozenset({"refused", "archived", "undelivered", "no_reply"})

# Full text kept per row; the model sees at most MAIL_TEXT_MODEL_CHARS of it.
MAIL_TEXT_MAX_CHARS = 32_000
MAIL_TEXT_MODEL_CHARS = 4_000
DEDUPE_KEY_MAX_CHARS = 128
# Inbound messages one sender may put in a mailbox per rolling hour before the rest
# are held: stored, but summarised instead of shown or rung for.
SENDER_MESSAGES_PER_HOUR = 30
# Sends to one session after the person last spoke in Otto's chat before the loop
# guard refuses more.
LOOP_GUARD_SENDS = 5
# When the person's last message can't be found, the guard counts sends this far back.
LOOP_GUARD_WINDOW_SECONDS = 24 * 3600
# Default reply deadline for a send that expects a reply.
DEFAULT_REPLY_WITHIN_SECONDS = 4 * 3600
MAX_REPLY_WITHIN_SECONDS = 7 * 24 * 3600
# An inbound message from a session joins Otto's newest open thread with it if
# Otto wrote to it within this window; otherwise it starts a new thread.
THREAD_JOIN_SECONDS = 7 * 24 * 3600
READ_PAGE_MAX = 50
# How far ahead a reminder may be set.
REMINDER_MIN_SECONDS = 60
REMINDER_MAX_SECONDS = 90 * 24 * 3600
REMINDER_TEXT_MAX_CHARS = 2_000
# Open reminders one person may have, so every one fits in a Needs-you or list read.
REMINDER_OPEN_MAX = 100
# How a reminder leaves the person's Needs-you list.
ReminderResolution = Literal["done", "cancelled"]


# A sender's or target's display name, as kept: one line of plain text.
LABEL_MAX_CHARS = 80
# Characters a label loses: brackets, angle brackets, braces, backticks, backslashes
# and control characters, so it can't pose as a fence or a system marker.
_LABEL_DROP = re.compile(r"[\[\]<>{}`\\\x00-\x1f\x7f]")
# References a row may carry: these keys, each with a short id-like value.
REF_KEYS = frozenset({"ticket", "session", "project", "pull_request"})
REFS_MAX = 10
_REF_VALUE = re.compile(r"[\w.#/:@-]{1,128}")


def clean_label(value: str | None) -> str | None:
    """*value* as one line of plain text, at most :data:`LABEL_MAX_CHARS`, or ``None``."""
    if not value:
        return None
    text = " ".join(_LABEL_DROP.sub(" ", value).split())[:LABEL_MAX_CHARS]
    return text or None


def clean_refs(refs: Iterable[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    """The references among *refs* the mailbox keeps: known keys, id-like values only."""
    kept: list[dict[str, str]] = []
    for ref in refs or ():
        if not isinstance(ref, Mapping):
            continue
        entry = {
            key: value
            for key, value in ref.items()
            if key in REF_KEYS and isinstance(value, str) and _REF_VALUE.fullmatch(value)
        }
        if entry:
            kept.append(entry)
        if len(kept) == REFS_MAX:
            break
    return kept


class MailboxError(Exception):
    """Base class for mailbox refusals a caller turns into an error response."""


class LoopGuardError(MailboxError):
    """Otto has sent too many messages to one session since the person last spoke."""


class UnknownThreadError(MailboxError):
    """A send named a thread this mailbox doesn't have."""


class ReminderTimeError(MailboxError):
    """A reminder's time is too soon or too far ahead."""


class ReminderLimitError(MailboxError):
    """The person already has :data:`REMINDER_OPEN_MAX` open reminders."""


@dataclass(frozen=True)
class MailSender:
    """Who a row came from or went to, as the mailbox recorded it.

    :param session_id: The other session, e.g. a project's Lead; ``None`` for
        server-written rows such as reminders.
    :param name: A display name for it, e.g. ``"acme Lead"``, when known.
    :param project_id: The project that session is filed in, when known.
    """

    session_id: str | None = None
    name: str | None = None
    project_id: str | None = None


@dataclass(frozen=True)
class AssistantMail:
    """One mailbox row.

    :param seq: Position in the owner's mailbox, allocated in write order; reads
        return rows in ``seq`` order.
    :param kind: See :data:`MailKind`.
    :param thread_id: The conversation this row belongs to, 32 hex characters.
    :param sender: The other side of the row.
    :param text: The full text, at most :data:`MAIL_TEXT_MAX_CHARS`.
    :param refs: References the row carries, e.g. ``[{"ticket": "T-12"}]``.
    :param created_at: When the row was written, Unix epoch seconds.
    :param deliver_at: When it becomes readable; later than ``created_at`` only for
        reminders and other scheduled rows.
    :param read_at: When a read returned it to Otto, or ``None`` while unread.
    :param held: Whether the per-sender limit held it back.
    :param reason: A notice's :data:`NoticeReason`.
    :param pending_id: For ``sent`` rows and their notices, the session-message
        ``pending_id`` the send returned, when it was queued.
    :param expects_reply: For ``sent`` rows, whether Otto asked for a reply.
    :param reply_by: For ``sent`` rows that expect a reply, the deadline.
    :param replied_at: For ``sent`` rows, when the other session replied.
    :param told: For inbound rows, whether the assistant told the person about it
        (``"told"`` or ``"not_told"``), or ``None`` while that's pending.
    :param told_reason: Why, in the assistant's words, when it said.
    :param resolved_at: For reminders, when the person marked it done or cancelled it.
    :param resolution: For resolved reminders, ``"done"`` or ``"cancelled"``.
    :param timezone: For reminders, the IANA zone to show the time in, e.g.
        ``"Europe/Paris"``; the row's times stay UTC.
    """

    seq: int
    kind: MailKind
    thread_id: str
    sender: MailSender
    text: str
    created_at: int
    deliver_at: int
    read_at: int | None = None
    held: bool = False
    refs: list[dict[str, Any]] = field(default_factory=list)
    reason: str | None = None
    pending_id: str | None = None
    expects_reply: bool = False
    reply_by: int | None = None
    replied_at: int | None = None
    told: str | None = None
    told_reason: str | None = None
    resolved_at: int | None = None
    resolution: str | None = None
    timezone: str | None = None


@dataclass(frozen=True)
class HeldSummary:
    """Messages one sender sent past its hourly limit, summarised for a read.

    :param sender: Who sent them.
    :param count: How many were held.
    :param first_seq: The first held row's ``seq``.
    :param last_seq: The last held row's ``seq``.
    """

    sender: MailSender
    count: int
    first_seq: int
    last_seq: int


@dataclass(frozen=True)
class MailRead:
    """One read of the mailbox.

    :param mail: The rows returned, in ``seq`` order, held rows left out.
    :param held: Held rows returned by this read, summarised per sender.
    :param next_since: Pass as ``since`` to acknowledge these rows and read on.
    :param more: Whether more readable rows wait after this page.
    :param acknowledged: How many earlier rows this read acknowledged.
    """

    mail: list[AssistantMail]
    held: list[HeldSummary]
    next_since: int
    more: bool
    acknowledged: int = 0


@dataclass(frozen=True)
class InboundResult:
    """What became of one inbound row.

    :param seq: The row's position.
    :param thread_id: The thread it joined.
    :param held: Whether the per-sender limit held it.
    :param deduplicated: Whether a row with the same dedupe key already existed;
        ``seq`` is then that row's.
    """

    seq: int
    thread_id: str
    held: bool = False
    deduplicated: bool = False


@dataclass(frozen=True)
class DoorbellState:
    """The doorbell's state for one owner.

    :param owner_user_id: The mailbox's owner.
    :param ring_due_at: When the sweeper next looks at this mailbox, or ``None`` when
        nothing is waiting.
    :param ring_started_at: When the ring now in flight went out, or ``None``.
    :param ring_attempts: Rings sent since the last read.
    :param unreachable_at: When the doorbell gave up, or ``None`` while Otto is
        reachable; cleared by the next read.
    :param session_id: The Otto session the doorbell last rang.
    """

    owner_user_id: str
    ring_due_at: int | None
    ring_started_at: int | None
    ring_attempts: int
    unreachable_at: int | None
    session_id: str | None


@dataclass(frozen=True)
class DoorbellClaim:
    """One replica's claim on a doorbell, for one look.

    :param before: The state before the claim.
    :param has_due: Whether any unread, unheld row is readable now.
    :param claimed_at: The claim's time; the release that follows must match it.
    """

    before: DoorbellState
    has_due: bool
    claimed_at: int


@dataclass(frozen=True)
class DueMailbox:
    """A mailbox the doorbell sweeper should look at now.

    :param workspace_id: Its workspace.
    :param owner_user_id: Its owner.
    :param ring_due_at: The value the sweeper saw; its claim is conditioned on it.
    """

    workspace_id: int
    owner_user_id: str
    ring_due_at: int


@dataclass(frozen=True)
class OverdueReply:
    """A send whose reply deadline has passed without a reply.

    :param workspace_id: Its workspace.
    :param owner_user_id: Its mailbox's owner.
    :param seq: The ``sent`` row.
    :param reply_due_at: The deadline the sweeper saw; its claim is conditioned on it.
    """

    workspace_id: int
    owner_user_id: str
    seq: int
    reply_due_at: int
