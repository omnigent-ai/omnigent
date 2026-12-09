"""Persistent store of each person's assistant mailbox and its doorbell state.

Rows live in ``assistant_mail``; each owner's ``assistant_mailboxes`` row numbers
them and holds the doorbell's state. Every write locks the owner's mailbox row
first, so one owner's writes run one at a time, rows get ``seq`` in write order,
and a read can't race an append or a ring. Sweeper discovery reads across
workspaces; everything else runs in the caller's workspace.

Doorbell rules this store keeps (the sweeper in
:mod:`omnigent.server.assistant_mailbox` decides when to ring):

- ``ring_due_at`` is the earliest time any unread row wants a ring: an agent
  message :data:`MESSAGE_DEBOUNCE_SECONDS` after it arrived, a notice at once, a
  scheduled row at its ``deliver_at``. Held rows never ring.
- ``ring_started_at`` marks a claim or a ring in flight. While it's set, appends
  leave ``ring_due_at`` alone, so a second ring can't start beside it.
- Delivery is at least once. A read returns unread rows and leaves them unread; the
  next read acknowledges them by ``seq``. Returned, unacknowledged rows hold the
  doorbell like a ring in flight; acknowledging everything resets it.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Collection, Sequence
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    ASSISTANT_MAIL_MAX_STORED_BYTES,
    SqlAssistantMail,
    SqlAssistantMailbox,
    current_workspace_id,
)
from omnigent.db.enum_codecs import decode_assistant_mail_kind, encode_assistant_mail_kind
from omnigent.db.envelope import ENVELOPE_CIPHER_OVERHEAD_MAX, seal
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities.assistant_mail import (
    DEDUPE_KEY_MAX_CHARS,
    INBOUND_KINDS,
    LOOP_GUARD_SENDS,
    MAIL_TEXT_MAX_CHARS,
    READ_PAGE_MAX,
    REMINDER_MAX_SECONDS,
    REMINDER_MIN_SECONDS,
    REMINDER_OPEN_MAX,
    SENDER_MESSAGES_PER_HOUR,
    THREAD_JOIN_SECONDS,
    TOLD_REASON_MAX_CHARS,
    AssistantMail,
    DoorbellClaim,
    DoorbellState,
    DueMailbox,
    HeldSummary,
    InboundResult,
    LoopGuardError,
    MailKind,
    MailRead,
    MailSender,
    OverdueReply,
    ReminderLimitError,
    ReminderResolution,
    ReminderTimeError,
    ToldStatus,
    UnknownThreadError,
    clean_label,
    clean_refs,
)

# An agent message waits this long before ringing, so a burst costs one turn.
MESSAGE_DEBOUNCE_SECONDS = 60
# Returned mail not acknowledged within this long gets the doorbell again.
ACK_WAIT_SECONDS = 600
# Soonest-due unread rows the next-ring computation looks at.
_NEXT_RING_SCAN = 500
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_SENT = encode_assistant_mail_kind("sent")
_MESSAGE = encode_assistant_mail_kind("message")
_REMINDER = encode_assistant_mail_kind("reminder")
_INBOUND_CODES = tuple(encode_assistant_mail_kind(kind) for kind in sorted(INBOUND_KINDS))
_SUGGESTION_CODES = (encode_assistant_mail_kind("brief"), encode_assistant_mail_kind("nudge"))


def ring_time(kind: str, *, created_at: int, deliver_at: int, held: bool) -> int | None:
    """When an unread row wants the doorbell, or ``None`` if it never does.

    :param kind: The row's kind, e.g. ``"message"``.
    :returns: Unix epoch seconds, e.g. ``created_at + 60`` for an agent message.
    """
    if held or kind in ("sent", "action"):
        return None
    if kind == "message":
        return created_at + MESSAGE_DEBOUNCE_SECONDS
    if kind == "notice":
        return created_at
    return deliver_at


def _new_thread_id() -> str:
    return uuid.uuid4().hex


def _fit(content: dict[str, Any]) -> dict[str, Any]:
    """*content* with its text shortened until the sealed envelope fits its column.

    The cipher overhead is counted so a deployment that encrypts envelopes still fits.
    """
    budget = ASSISTANT_MAIL_MAX_STORED_BYTES - ENVELOPE_CIPHER_OVERHEAD_MAX
    text = str(content.get("text") or "")[:MAIL_TEXT_MAX_CHARS]
    fitted = {**content, "text": text}
    while len(seal(fitted)) > budget:
        if not text:
            raise ValueError("assistant mail content does not fit even without text")
        text = text[: len(text) * 3 // 4]
        fitted = {**content, "text": text, "truncated": True}
    return fitted


def _sender_content(sender: MailSender) -> dict[str, Any]:
    return {"name": clean_label(sender.name), "project_id": sender.project_id}


def _to_mail(row: SqlAssistantMail) -> AssistantMail:
    content = row.content or {}
    sender = content.get("sender") or {}
    return AssistantMail(
        seq=row.seq,
        kind=decode_assistant_mail_kind(row.kind),  # type: ignore[arg-type]
        thread_id=row.thread_id,
        sender=MailSender(
            session_id=row.counterpart_session_id,
            name=sender.get("name"),
            project_id=sender.get("project_id"),
        ),
        text=str(content.get("text") or ""),
        created_at=row.created_at,
        deliver_at=row.deliver_at,
        read_at=row.read_at,
        held=bool(row.held),
        refs=list(content.get("refs") or []),
        reason=content.get("reason"),
        pending_id=content.get("pending_id"),
        expects_reply=bool(content.get("expects_reply")),
        reply_by=content.get("reply_by"),
        replied_at=row.replied_at,
        told=(content.get("told") or {}).get("status"),
        told_reason=(content.get("told") or {}).get("reason"),
        resolved_at=row.resolved_at,
        resolution=content.get("resolution"),
        timezone=content.get("timezone"),
    )


def _to_state(box: SqlAssistantMailbox) -> DoorbellState:
    return DoorbellState(
        owner_user_id=box.owner_user_id,
        ring_due_at=box.ring_due_at,
        ring_started_at=box.ring_started_at,
        ring_attempts=box.ring_attempts,
        unreachable_at=box.unreachable_at,
        session_id=box.session_id,
    )


class AssistantMailStore:
    """SQLAlchemy-backed store of assistant mailboxes."""

    def __init__(self, storage_location: str, *, clock: Callable[[], int] = now_epoch) -> None:
        """Initialize the store.

        :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
        :param clock: Returns the current Unix epoch seconds; tests pass a fake.
        """
        self.storage_location = storage_location
        engine = get_or_create_engine(storage_location)
        self._dialect = engine.dialect.name
        self._clock = clock
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.assistant_mail_store"
        )
        self._write_session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.assistant_mail_store", immediate=True
        )

    def clock(self) -> int:
        """The store's current time, Unix epoch seconds."""
        return self._clock()

    # ── Locking and allocation ────────────────────────

    def _lock_mailbox(self, session: Session, owner: str, now: int) -> SqlAssistantMailbox:
        """Lock the owner's mailbox row, creating it on first use."""
        values = {
            "workspace_id": current_workspace_id(),
            "owner_user_id": owner,
            "next_seq": 1,
            "ring_attempts": 0,
            "updated_at": now,
        }
        if self._dialect == "mysql":
            statement: Any = (
                mysql_insert(SqlAssistantMailbox)
                .values(**values)
                .on_duplicate_key_update(next_seq=SqlAssistantMailbox.next_seq)
            )
        elif self._dialect in _SQLITE_FAMILY:
            statement = (
                sqlite_insert(SqlAssistantMailbox).values(**values).on_conflict_do_nothing()
            )
        else:
            statement = pg_insert(SqlAssistantMailbox).values(**values).on_conflict_do_nothing()
        session.execute(statement)
        # SQLite has no FOR UPDATE; its immediate transaction already holds the write lock.
        box = session.get(
            SqlAssistantMailbox,
            (current_workspace_id(), owner),
            with_for_update=True,
            populate_existing=True,
        )
        assert box is not None
        return box

    def _insert(
        self,
        session: Session,
        box: SqlAssistantMailbox,
        *,
        kind: MailKind,
        thread_id: str,
        counterpart_session_id: str | None,
        content: dict[str, Any],
        now: int,
        deliver_at: int | None = None,
        held: bool = False,
        dedupe_key: str | None = None,
        read_at: int | None = None,
        reply_due_at: int | None = None,
    ) -> SqlAssistantMail:
        """Insert one row at the mailbox's next ``seq`` and move the doorbell if it wants one."""
        if dedupe_key is not None and len(dedupe_key) > DEDUPE_KEY_MAX_CHARS:
            raise ValueError(f"dedupe_key exceeds {DEDUPE_KEY_MAX_CHARS} characters")
        row = SqlAssistantMail(
            owner_user_id=box.owner_user_id,
            seq=box.next_seq,
            kind=encode_assistant_mail_kind(kind),
            thread_id=thread_id,
            counterpart_session_id=counterpart_session_id,
            content=_fit(content),
            held=1 if held else 0,
            dedupe_key=dedupe_key,
            created_at=now,
            deliver_at=now if deliver_at is None else deliver_at,
            read_at=read_at,
            reply_due_at=reply_due_at,
        )
        session.add(row)
        box.next_seq += 1
        box.updated_at = now
        wanted = ring_time(kind, created_at=now, deliver_at=row.deliver_at, held=held)
        if wanted is not None and read_at is None and box.ring_started_at is None:
            box.ring_due_at = wanted if box.ring_due_at is None else min(box.ring_due_at, wanted)
            if box.unreachable_at is not None:
                # New mail after giving up earns a fresh set of rings.
                box.ring_attempts = 0
        session.flush()
        return row

    def _by_dedupe_key(self, session: Session, owner: str, key: str) -> SqlAssistantMail | None:
        return session.scalars(
            select(SqlAssistantMail).where(
                SqlAssistantMail.workspace_id == current_workspace_id(),
                SqlAssistantMail.owner_user_id == owner,
                SqlAssistantMail.dedupe_key == key,
            )
        ).first()

    def _next_ring_at(self, session: Session, owner: str) -> int | None:
        """The earliest ring any unread, unheld row wants, scheduled rows included.

        A row's ring is its ``deliver_at`` or at most :data:`MESSAGE_DEBOUNCE_SECONDS`
        after it, so the soonest-due rows hold the earliest ring.
        """
        rows = session.execute(
            select(
                SqlAssistantMail.kind,
                SqlAssistantMail.held,
                SqlAssistantMail.created_at,
                SqlAssistantMail.deliver_at,
            )
            .where(
                SqlAssistantMail.workspace_id == current_workspace_id(),
                SqlAssistantMail.owner_user_id == owner,
                SqlAssistantMail.read_at.is_(None),
                SqlAssistantMail.held == 0,
            )
            .order_by(SqlAssistantMail.deliver_at)
            .limit(_NEXT_RING_SCAN)
        ).all()
        times = [
            wanted
            for kind, held, created_at, deliver_at in rows
            if (
                wanted := ring_time(
                    decode_assistant_mail_kind(kind),
                    created_at=created_at,
                    deliver_at=deliver_at,
                    held=bool(held),
                )
            )
            is not None
        ]
        return min(times) if times else None

    # ── Inbound ───────────────────────────────────────

    def append_inbound(
        self,
        owner: str,
        sender: MailSender,
        text: str,
        *,
        kind: MailKind = "message",
        refs: Sequence[dict[str, Any]] | None = None,
        thread_id: str | None = None,
    ) -> InboundResult:
        """Save a message another session sent the owner's assistant.

        It joins the given thread, else the assistant's newest thread with the sender
        from the last :data:`THREAD_JOIN_SECONDS`, else a new one; sends in that thread
        to the sender count as replied. Past :data:`SENDER_MESSAGES_PER_HOUR` from one
        sender in an hour, the row is held: kept, but summarised and never rung for.

        :param owner: The mailbox's owner, e.g. ``"alice@example.com"``.
        :param sender: Who sent it; ``session_id`` is required.
        :param text: The message.
        :param kind: An inbound kind; agents' messages are ``"message"``.
        :param refs: References it carries, e.g. ``[{"ticket": "T-12"}]``.
        :param thread_id: A thread the sender named, 32 hex characters.
        """
        if kind not in INBOUND_KINDS:
            raise ValueError(f"{kind!r} is not an inbound mail kind")
        if sender.session_id is None:
            raise ValueError("an inbound message needs its sender's session")
        now = self._clock()

        def write(session: Session) -> InboundResult:
            box = self._lock_mailbox(session, owner, now)
            recent = (
                select(SqlAssistantMail.seq)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.counterpart_session_id == sender.session_id,
                    SqlAssistantMail.created_at > now - 3600,
                    SqlAssistantMail.kind == _MESSAGE,
                )
                .limit(SENDER_MESSAGES_PER_HOUR)
                .subquery()
            )
            held = (
                session.execute(select(func.count()).select_from(recent)).scalar_one()
                >= SENDER_MESSAGES_PER_HOUR
            )
            joined = thread_id or self._open_thread(session, owner, sender.session_id, now)
            row = self._insert(
                session,
                box,
                kind=kind,
                thread_id=joined or _new_thread_id(),
                counterpart_session_id=sender.session_id,
                content={
                    "text": text,
                    "sender": _sender_content(sender),
                    "refs": clean_refs(refs),
                },
                now=now,
                held=held,
            )
            if joined is not None:
                session.execute(
                    update(SqlAssistantMail)
                    .where(
                        SqlAssistantMail.workspace_id == current_workspace_id(),
                        SqlAssistantMail.owner_user_id == owner,
                        SqlAssistantMail.thread_id == joined,
                        SqlAssistantMail.counterpart_session_id == sender.session_id,
                        SqlAssistantMail.kind == _SENT,
                        SqlAssistantMail.replied_at.is_(None),
                    )
                    .values(replied_at=now, reply_due_at=None)
                )
            return InboundResult(seq=row.seq, thread_id=row.thread_id, held=held)

        return run_write_transaction(self._write_session, "append_inbound_mail", write)

    def _open_thread(self, session: Session, owner: str, counterpart: str, now: int) -> str | None:
        """The thread of the assistant's newest recent send to *counterpart*."""
        return session.scalars(
            select(SqlAssistantMail.thread_id)
            .where(
                SqlAssistantMail.workspace_id == current_workspace_id(),
                SqlAssistantMail.owner_user_id == owner,
                SqlAssistantMail.counterpart_session_id == counterpart,
                SqlAssistantMail.created_at > now - THREAD_JOIN_SECONDS,
                SqlAssistantMail.kind == _SENT,
            )
            .order_by(SqlAssistantMail.created_at.desc(), SqlAssistantMail.seq.desc())
            .limit(1)
        ).first()

    def append_notice(
        self,
        owner: str,
        *,
        reason: str,
        text: str,
        dedupe_key: str,
        counterpart_session_id: str | None = None,
        thread_id: str | None = None,
        pending_id: str | None = None,
    ) -> InboundResult:
        """Save a delivery notice the server writes, once per *dedupe_key*.

        :param reason: A :data:`~omnigent.entities.assistant_mail.NoticeReason`.
        :param dedupe_key: Names the event, e.g. ``"undelivered:pending_ab12"``; a
            second notice with it returns the first.
        """
        now = self._clock()

        def write(session: Session) -> InboundResult:
            box = self._lock_mailbox(session, owner, now)
            existing = self._by_dedupe_key(session, owner, dedupe_key)
            if existing is not None:
                return InboundResult(
                    seq=existing.seq, thread_id=existing.thread_id, deduplicated=True
                )
            row = self._insert(
                session,
                box,
                kind="notice",
                thread_id=thread_id or _new_thread_id(),
                counterpart_session_id=counterpart_session_id,
                content={"text": text, "reason": reason, "pending_id": pending_id},
                now=now,
                dedupe_key=dedupe_key,
            )
            return InboundResult(seq=row.seq, thread_id=row.thread_id)

        return run_write_transaction(self._write_session, "append_mail_notice", write)

    def append_scheduled(
        self,
        owner: str,
        *,
        kind: MailKind,
        text: str,
        deliver_at: int,
        refs: Sequence[dict[str, Any]] | None = None,
        dedupe_key: str | None = None,
    ) -> InboundResult:
        """Save a reminder, nudge or brief that becomes readable at *deliver_at*."""
        if kind not in ("reminder", "nudge", "brief"):
            raise ValueError(f"{kind!r} is not a scheduled mail kind")
        now = self._clock()

        def write(session: Session) -> InboundResult:
            box = self._lock_mailbox(session, owner, now)
            if dedupe_key is not None:
                existing = self._by_dedupe_key(session, owner, dedupe_key)
                if existing is not None:
                    return InboundResult(
                        seq=existing.seq, thread_id=existing.thread_id, deduplicated=True
                    )
            row = self._insert(
                session,
                box,
                kind=kind,
                thread_id=_new_thread_id(),
                counterpart_session_id=None,
                content={"text": text, "refs": clean_refs(refs)},
                now=now,
                deliver_at=deliver_at,
                dedupe_key=dedupe_key,
            )
            return InboundResult(seq=row.seq, thread_id=row.thread_id)

        return run_write_transaction(self._write_session, "append_scheduled_mail", write)

    def existing_dedupe_keys(self, owner: str, keys: Sequence[str]) -> set[str]:
        """Which of *keys* the owner's mailbox already holds a row for."""
        if not keys:
            return set()
        with self._session("select_existing_mail_dedupe_keys") as session:
            rows = session.scalars(
                select(SqlAssistantMail.dedupe_key).where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.dedupe_key.in_(list(keys)),
                )
            )
            return {key for key in rows if key is not None}

    def messages_since(self, owner: str, since: int, *, limit: int = 200) -> list[AssistantMail]:
        """Agent messages that reached the owner's mailbox at or after *since*, oldest first."""
        with self._session("select_mail_messages_since") as session:
            rows = session.scalars(
                select(SqlAssistantMail)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.kind == _MESSAGE,
                    SqlAssistantMail.created_at >= since,
                )
                .order_by(SqlAssistantMail.seq)
                .limit(limit)
            )
            return [_to_mail(row) for row in rows]

    def scheduled_ring_times(self, owner: str, *, since: int, until: int) -> set[int]:
        """The distinct times the owner's briefs and nudges ring in ``[since, until)``.

        Rows sharing a time share one ring, so this counts the unasked rings of a day.
        """
        with self._session("select_suggestion_ring_times") as session:
            rows = session.scalars(
                select(SqlAssistantMail.deliver_at)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.kind.in_(_SUGGESTION_CODES),
                    SqlAssistantMail.held == 0,
                    SqlAssistantMail.deliver_at >= since,
                    SqlAssistantMail.deliver_at < until,
                )
                .distinct()
            )
            return set(rows)

    # ── Reminders ─────────────────────────────────────

    def add_reminder(
        self, owner: str, *, text: str, deliver_at: int, timezone: str | None = None
    ) -> tuple[AssistantMail, bool]:
        """Save a reminder that becomes due at *deliver_at*, an absolute UTC time.

        The same text for the same time is one open reminder, so a retried create
        returns the first instead of adding a second. Once that one is done or
        cancelled, asking again sets a new one.

        :param timezone: The IANA zone the person thinks in, kept for display only.
        :returns: The reminder, and whether it already existed.
        :raises ReminderTimeError: *deliver_at* is under :data:`REMINDER_MIN_SECONDS`
            or over :data:`REMINDER_MAX_SECONDS` away.
        :raises ReminderLimitError: The owner already has :data:`REMINDER_OPEN_MAX`
            open reminders.
        """
        now = self._clock()
        if deliver_at < now + REMINDER_MIN_SECONDS:
            raise ReminderTimeError(
                f"A reminder must be at least {REMINDER_MIN_SECONDS} seconds away"
            )
        if deliver_at > now + REMINDER_MAX_SECONDS:
            raise ReminderTimeError(
                f"A reminder can be at most {REMINDER_MAX_SECONDS // 86400} days away"
            )
        digest = hashlib.sha256(f"{deliver_at}\n{text}".encode()).hexdigest()[:32]
        key = f"reminder:{digest}"

        def write(session: Session) -> tuple[AssistantMail, bool]:
            box = self._lock_mailbox(session, owner, now)
            existing = self._by_dedupe_key(session, owner, key)
            if existing is not None and existing.resolved_at is None:
                return _to_mail(existing), True
            if existing is not None:
                # A resolved reminder gives its key up to the new one.
                existing.dedupe_key = None
                session.flush()
            open_count = session.scalar(
                select(func.count()).where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.kind == _REMINDER,
                    SqlAssistantMail.resolved_at.is_(None),
                )
            )
            if (open_count or 0) >= REMINDER_OPEN_MAX:
                raise ReminderLimitError(
                    f"There are already {REMINDER_OPEN_MAX} open reminders; mark some done "
                    "or cancel them first"
                )
            row = self._insert(
                session,
                box,
                kind="reminder",
                thread_id=_new_thread_id(),
                counterpart_session_id=None,
                content={"text": text, "refs": [], "timezone": timezone},
                now=now,
                deliver_at=deliver_at,
                dedupe_key=key,
            )
            return _to_mail(row), False

        return run_write_transaction(self._write_session, "add_reminder", write)

    def reminders(self, owner: str, *, due: bool, limit: int = 100) -> list[AssistantMail]:
        """The owner's open reminders, soonest first: due ones, or upcoming ones."""
        now = self._clock()
        statement = select(SqlAssistantMail).where(
            SqlAssistantMail.workspace_id == current_workspace_id(),
            SqlAssistantMail.owner_user_id == owner,
            SqlAssistantMail.kind == _REMINDER,
            SqlAssistantMail.resolved_at.is_(None),
        )
        statement = statement.where(
            SqlAssistantMail.deliver_at <= now if due else SqlAssistantMail.deliver_at > now
        )
        with self._session("select_open_reminders") as session:
            rows = session.scalars(
                statement.order_by(SqlAssistantMail.deliver_at, SqlAssistantMail.seq).limit(limit)
            )
            return [_to_mail(row) for row in rows]

    def resolve_reminder(
        self, owner: str, seq: int, resolution: ReminderResolution
    ) -> AssistantMail | None:
        """Mark an open reminder done or cancelled, so it leaves Needs you.

        A reminder resolved before the assistant read it is closed for the assistant
        too: it won't ring or be read later.

        :returns: The reminder, or ``None`` when there's no open reminder at *seq*.
        """
        now = self._clock()

        def write(session: Session) -> AssistantMail | None:
            box = self._lock_mailbox(session, owner, now)
            row = session.get(
                SqlAssistantMail, (current_workspace_id(), owner, seq), with_for_update=True
            )
            if row is None or row.kind != _REMINDER or row.resolved_at is not None:
                return None
            row.resolved_at = now
            row.content = _fit({**row.content, "resolution": resolution})
            if row.read_at is None:
                row.read_at = now
                session.flush()
                if box.ring_started_at is None:
                    box.ring_due_at = self._next_ring_at(session, owner)
            box.updated_at = now
            return _to_mail(row)

        return run_write_transaction(self._write_session, "resolve_reminder", write)

    # ── Sends ─────────────────────────────────────────

    def record_send(
        self,
        owner: str,
        *,
        target_session_id: str,
        text: str,
        person_spoke_at: int | None,
        thread_id: str | None = None,
        expects_reply: bool = False,
        reply_within: int | None = None,
        target: MailSender | None = None,
    ) -> AssistantMail:
        """Record a send before it goes out; it's written read, as nobody needs to read it.

        :param person_spoke_at: When the person last wrote in the assistant's chat;
            sends to *target_session_id* since then count toward the loop guard.
        :param thread_id: The thread this answers; ``None`` starts a new one.
        :param reply_within: Seconds the reply may take when *expects_reply*.
        :raises LoopGuardError: The assistant already sent :data:`LOOP_GUARD_SENDS`
            messages to this session since the person last spoke.
        :raises UnknownThreadError: *thread_id* isn't one of this mailbox's threads.
        """
        now = self._clock()
        since = person_spoke_at or 0

        def write(session: Session) -> AssistantMail:
            box = self._lock_mailbox(session, owner, now)
            if thread_id is not None and not self._has_thread(session, owner, thread_id):
                raise UnknownThreadError(thread_id)
            sent = select(SqlAssistantMail.seq).where(
                SqlAssistantMail.workspace_id == current_workspace_id(),
                SqlAssistantMail.owner_user_id == owner,
                SqlAssistantMail.counterpart_session_id == target_session_id,
                SqlAssistantMail.created_at > since,
                SqlAssistantMail.kind == _SENT,
            )
            count = session.execute(
                select(func.count()).select_from(sent.limit(LOOP_GUARD_SENDS).subquery())
            ).scalar_one()
            if count >= LOOP_GUARD_SENDS:
                raise LoopGuardError(target_session_id)
            reply_by = now + reply_within if expects_reply and reply_within else None
            row = self._insert(
                session,
                box,
                kind="sent",
                thread_id=thread_id or _new_thread_id(),
                counterpart_session_id=target_session_id,
                content={
                    "text": text,
                    "sender": _sender_content(target or MailSender()),
                    "expects_reply": expects_reply,
                    "reply_by": reply_by,
                },
                now=now,
                read_at=now,
                reply_due_at=reply_by,
            )
            return _to_mail(row)

        return run_write_transaction(self._write_session, "record_mail_send", write)

    def _has_thread(self, session: Session, owner: str, thread_id: str) -> bool:
        return (
            session.execute(
                select(SqlAssistantMail.seq)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.thread_id == thread_id,
                )
                .limit(1)
            ).first()
            is not None
        )

    def settle_send(
        self, owner: str, seq: int, *, delivery: str, pending_id: str | None = None
    ) -> None:
        """Record what became of a send.

        :param delivery: ``"queued"``, ``"refused"`` or ``"unconfirmed"``. A refused
            send expects no reply, so its deadline closes.
        :param pending_id: The session-message id a queued send returned; a later
            "not delivered" report for it finds the send through it.
        """
        now = self._clock()

        def write(session: Session) -> None:
            self._lock_mailbox(session, owner, now)
            row = session.get(
                SqlAssistantMail, (current_workspace_id(), owner, seq), with_for_update=True
            )
            if row is None or row.kind != _SENT:
                return
            row.content = _fit({**row.content, "delivery": delivery, "pending_id": pending_id})
            if pending_id is not None and len(f"sent:{pending_id}") <= DEDUPE_KEY_MAX_CHARS:
                row.dedupe_key = f"sent:{pending_id}"
            if delivery == "refused":
                row.reply_due_at = None

        run_write_transaction(self._write_session, "settle_mail_send", write)

    def notice_undelivered(
        self,
        owner: str,
        *,
        pending_id: str,
        target_session_id: str,
        text_for: Callable[[AssistantMail | None], str],
    ) -> InboundResult:
        """Save the notice for a send the relay settled as never delivered.

        The notice joins the send's thread and closes its reply deadline. It's written
        once per *pending_id*.

        :param text_for: Builds the notice's text from the send, or ``None`` when no send
            was recorded for *pending_id*.
        """
        now = self._clock()

        def write(session: Session) -> InboundResult:
            box = self._lock_mailbox(session, owner, now)
            key = f"undelivered:{pending_id}"
            existing = self._by_dedupe_key(session, owner, key)
            if existing is not None:
                return InboundResult(
                    seq=existing.seq, thread_id=existing.thread_id, deduplicated=True
                )
            send = self._by_dedupe_key(session, owner, f"sent:{pending_id}")
            if send is not None:
                send.reply_due_at = None
            row = self._insert(
                session,
                box,
                kind="notice",
                thread_id=send.thread_id if send is not None else _new_thread_id(),
                counterpart_session_id=target_session_id,
                content={
                    "text": text_for(_to_mail(send) if send is not None else None),
                    "reason": "undelivered",
                    "pending_id": pending_id,
                },
                now=now,
                dedupe_key=key,
            )
            return InboundResult(seq=row.seq, thread_id=row.thread_id)

        return run_write_transaction(self._write_session, "append_undelivered_notice", write)

    # ── Reads ─────────────────────────────────────────

    def read(
        self, owner: str, *, since: int | None = None, limit: int = READ_PAGE_MAX
    ) -> MailRead:
        """Acknowledge rows through *since*, then return unread rows in ``seq`` order.

        Delivery is at least once: a returned row stays unread, and comes back on the
        next read, until a later read acknowledges it by passing a ``since`` at or past
        its ``seq``. Only rows a read returned can be acknowledged, so a row that came
        due meanwhile is never taken as seen. ``read_at`` is the acknowledgement.

        Returned, unacknowledged rows hold the doorbell like a ring in flight, so it
        rings again after :data:`ACK_WAIT_SECONDS` if no acknowledgement comes. Once
        everything returned is acknowledged, the doorbell resets, its attempts too. Any
        read shows the assistant is reachable, so it clears the unreachable mark.

        :param since: The ``next_since`` of the read being acknowledged; ``None``
            acknowledges nothing.
        :param limit: Rows per read, at most :data:`READ_PAGE_MAX`.
        """
        limit = max(1, min(limit, READ_PAGE_MAX))
        now = self._clock()

        def write(session: Session) -> MailRead:
            box = self._lock_mailbox(session, owner, now)
            unread = (
                SqlAssistantMail.workspace_id == current_workspace_id(),
                SqlAssistantMail.owner_user_id == owner,
                SqlAssistantMail.kind.in_(_INBOUND_CODES),
                SqlAssistantMail.read_at.is_(None),
            )
            acked = 0
            if since is not None:
                result = cast(
                    CursorResult[tuple[object]],
                    session.execute(
                        update(SqlAssistantMail)
                        .where(
                            *unread,
                            SqlAssistantMail.returned_at.is_not(None),
                            SqlAssistantMail.seq <= since,
                        )
                        .values(read_at=now)
                    ),
                )
                acked = result.rowcount
            # Every unread due row, including one that came due with a lower seq after
            # an earlier read; what was acknowledged above is no longer unread.
            statement = select(SqlAssistantMail).where(*unread, SqlAssistantMail.deliver_at <= now)
            rows = list(session.scalars(statement.order_by(SqlAssistantMail.seq).limit(limit + 1)))
            more, rows = len(rows) > limit, rows[:limit]
            for row in rows:
                row.returned_at = now
            box.unreachable_at = None
            box.updated_at = now
            if rows:
                # Awaiting the acknowledgement, as a ring in flight awaits its read.
                box.ring_started_at = now
                box.ring_due_at = now + ACK_WAIT_SECONDS
            else:
                session.flush()
                box.ring_attempts = 0
                box.ring_started_at = None
                box.ring_due_at = self._next_ring_at(session, owner)
            held: dict[str | None, list[SqlAssistantMail]] = {}
            for row in rows:
                if row.held:
                    held.setdefault(row.counterpart_session_id, []).append(row)
            summaries = [
                HeldSummary(
                    sender=_to_mail(group[0]).sender,
                    count=len(group),
                    first_seq=group[0].seq,
                    last_seq=group[-1].seq,
                )
                for group in held.values()
            ]
            next_since = max([row.seq for row in rows] + [since or 0])
            return MailRead(
                mail=[_to_mail(row) for row in rows if not row.held],
                held=summaries,
                next_since=next_since,
                more=more,
                acknowledged=acked,
            )

        return run_write_transaction(self._write_session, "read_mail", write)

    def note_told(
        self, owner: str, seqs: Sequence[int], *, status: ToldStatus, reason: str | None = None
    ) -> int:
        """Record whether the assistant told the person about inbound rows, and why.

        Only inbound rows take a note; a later note replaces an earlier one.

        :returns: How many rows were noted.
        """
        if not seqs:
            return 0
        now = self._clock()
        note = {"status": status, "reason": (reason or "")[:TOLD_REASON_MAX_CHARS] or None}

        def write(session: Session) -> int:
            self._lock_mailbox(session, owner, now)
            rows = session.scalars(
                select(SqlAssistantMail).where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.seq.in_(sorted(set(seqs))[:READ_PAGE_MAX]),
                    SqlAssistantMail.kind.in_(_INBOUND_CODES),
                )
            ).all()
            for row in rows:
                row.content = _fit({**row.content, "told": {**note, "at": now}})
            return len(rows)

        return run_write_transaction(self._write_session, "note_mail_told", write)

    def record_action(
        self,
        owner: str,
        *,
        text: str,
        refs: Sequence[dict[str, Any]] | None = None,
        thread_id: str | None = None,
        counterpart: MailSender | None = None,
    ) -> AssistantMail:
        """Record something the assistant did for the person, for their Activity log.

        It's written read, so it never rings or comes back in a read.

        :param text: What it did, in plain words, e.g. ``"Filed 'Fix the sync' on acme"``.
        :param refs: What it acted on, e.g. ``[{"ticket": "T-12"}]``.
        :param thread_id: The thread it belongs to, when it answers one.
        :param counterpart: The session it acted with, if any.
        """
        now = self._clock()

        def write(session: Session) -> AssistantMail:
            box = self._lock_mailbox(session, owner, now)
            sender = counterpart or MailSender()
            row = self._insert(
                session,
                box,
                kind="action",
                thread_id=thread_id or _new_thread_id(),
                counterpart_session_id=sender.session_id,
                content={
                    "text": text,
                    "sender": _sender_content(sender),
                    "refs": clean_refs(refs),
                },
                now=now,
                read_at=now,
            )
            return _to_mail(row)

        return run_write_transaction(self._write_session, "record_mail_action", write)

    def activity(
        self,
        owner: str,
        *,
        before: int | None = None,
        limit: int = 50,
        kinds: Sequence[str] | None = None,
    ) -> tuple[list[AssistantMail], int | None]:
        """The owner's rows newest first, for their Activity log.

        :param before: Return rows with a lower ``seq`` than this; ``None`` starts at
            the newest.
        :param kinds: Only rows of these kinds; ``None`` returns every kind.
        :returns: The page, and the ``before`` for the next page, or ``None`` at the end.
        """
        statement = select(SqlAssistantMail).where(
            SqlAssistantMail.workspace_id == current_workspace_id(),
            SqlAssistantMail.owner_user_id == owner,
        )
        if before is not None:
            statement = statement.where(SqlAssistantMail.seq < before)
        if kinds is not None:
            statement = statement.where(
                SqlAssistantMail.kind.in_(sorted({encode_assistant_mail_kind(k) for k in kinds}))
            )
        with self._session("list_mail_activity") as session:
            rows = list(
                session.scalars(statement.order_by(SqlAssistantMail.seq.desc()).limit(limit + 1))
            )
        page = rows[:limit]
        next_before = page[-1].seq if len(rows) > limit else None
        return [_to_mail(row) for row in page], next_before

    def get(self, owner: str, seq: int) -> AssistantMail | None:
        """One row by ``seq``, or ``None``."""
        with self._session("select_mail") as session:
            row = session.get(SqlAssistantMail, (current_workspace_id(), owner, seq))
            return _to_mail(row) if row is not None else None

    def thread(self, owner: str, thread_id: str, *, limit: int = 100) -> list[AssistantMail]:
        """A thread's rows in ``seq`` order, sends included, for Activity."""
        with self._session("select_mail_thread") as session:
            rows = session.scalars(
                select(SqlAssistantMail)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.thread_id == thread_id,
                )
                .order_by(SqlAssistantMail.seq)
                .limit(limit)
            )
            return [_to_mail(row) for row in rows]

    def sent_to(self, owner: str, session_ids: Collection[str]) -> set[str]:
        """Which of *session_ids* the owner's assistant has sent a message to."""
        if not session_ids:
            return set()
        with self._session("select_mail_send_targets") as session:
            targets = session.scalars(
                select(SqlAssistantMail.counterpart_session_id)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.counterpart_session_id.in_(sorted(session_ids)),
                    SqlAssistantMail.kind == _SENT,
                )
                .distinct()
            )
            return {target for target in targets if target is not None}

    # ── Doorbell ──────────────────────────────────────

    def doorbell(self, owner: str) -> DoorbellState | None:
        """The owner's doorbell state, or ``None`` before their first mail."""
        with self._session("select_doorbell") as session:
            box = session.get(SqlAssistantMailbox, (current_workspace_id(), owner))
            return _to_state(box) if box is not None else None

    def due_mailboxes(self, now: int, *, limit: int = 100) -> list[DueMailbox]:
        """Mailboxes in every workspace whose doorbell is due a look at *now*."""
        with self._session("discover_due_doorbells") as session:
            rows = session.execute(
                select(
                    SqlAssistantMailbox.workspace_id,
                    SqlAssistantMailbox.owner_user_id,
                    SqlAssistantMailbox.ring_due_at,
                )
                .where(SqlAssistantMailbox.ring_due_at <= now)
                .order_by(SqlAssistantMailbox.ring_due_at)
                .limit(limit)
            ).all()
            return [DueMailbox(workspace, owner, due) for workspace, owner, due in rows]

    def claim_doorbell(
        self, owner: str, *, observed_due_at: int, lease_seconds: int
    ) -> DoorbellClaim | None:
        """Claim the owner's doorbell for one look, if no other replica moved it first.

        The claim marks a ring in progress and pushes ``ring_due_at`` out by
        *lease_seconds*, so a replica that dies mid-ring hands the mailbox back.

        :returns: The claim, or ``None`` when ``ring_due_at`` no longer matches
            *observed_due_at* because another replica moved it first.
        """
        now = self._clock()

        def write(session: Session) -> DoorbellClaim | None:
            box = self._lock_mailbox(session, owner, now)
            if box.ring_due_at != observed_due_at:
                return None
            before = _to_state(box)
            due = session.execute(
                select(SqlAssistantMail.seq)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.read_at.is_(None),
                    SqlAssistantMail.held == 0,
                    SqlAssistantMail.deliver_at <= now,
                )
                .limit(1)
            ).first()
            box.ring_started_at = now
            box.ring_due_at = now + lease_seconds
            box.updated_at = now
            return DoorbellClaim(before=before, has_due=due is not None, claimed_at=now)

        return run_write_transaction(self._write_session, "claim_doorbell", write)

    def release_doorbell(
        self,
        owner: str,
        *,
        claimed_at: int,
        ring_due_at: int | None,
        ring_attempts: int | None = None,
        in_flight: bool = False,
        session_id: str | None = None,
        unreachable: bool | None = None,
    ) -> bool:
        """Record what a claimed look did, unless a read already reset the doorbell.

        :param claimed_at: The ``ring_started_at`` the claim set; nothing changes when
            it no longer matches, because a read reset the doorbell after the claim.
        :param ring_due_at: When to look next. ``None`` asks for the next unread row's
            ring time instead, or no look at all when nothing is unread.
        :param ring_attempts: The new attempt count; ``None`` keeps it.
        :param in_flight: Whether a ring went out and awaits a read.
        :param session_id: The assistant session that was rung.
        :param unreachable: ``True`` marks the assistant unreachable (keeping the first
            time), ``False`` clears the mark, ``None`` keeps it.
        :returns: Whether the release applied.
        """
        now = self._clock()

        def write(session: Session) -> bool:
            box = self._lock_mailbox(session, owner, now)
            if box.ring_started_at != claimed_at:
                return False
            box.ring_started_at = claimed_at if in_flight else None
            next_due = ring_due_at
            if next_due is None:
                next_due = self._next_ring_at(session, owner)
                if next_due is not None:
                    next_due = max(next_due, now)
            box.ring_due_at = next_due
            if ring_attempts is not None:
                box.ring_attempts = ring_attempts
            if session_id is not None:
                box.session_id = session_id
            if unreachable is True and box.unreachable_at is None:
                box.unreachable_at = now
            elif unreachable is False:
                box.unreachable_at = None
            box.updated_at = now
            return True

        return run_write_transaction(self._write_session, "release_doorbell", write)

    def nudge_doorbell(self, owner: str) -> bool:
        """Ring now for anything unread and due, as when the assistant's host comes back.

        Leaves a ring in flight alone. An unreachable doorbell gets one probe now.

        :returns: Whether the doorbell was moved up.
        """
        now = self._clock()

        def write(session: Session) -> bool:
            box = session.get(
                SqlAssistantMailbox,
                (current_workspace_id(), owner),
                with_for_update=True,
                populate_existing=True,
            )
            if box is None or box.ring_started_at is not None:
                return False
            if box.ring_due_at is not None and box.ring_due_at <= now:
                return False
            due = session.execute(
                select(SqlAssistantMail.seq)
                .where(
                    SqlAssistantMail.workspace_id == current_workspace_id(),
                    SqlAssistantMail.owner_user_id == owner,
                    SqlAssistantMail.read_at.is_(None),
                    SqlAssistantMail.held == 0,
                    SqlAssistantMail.deliver_at <= now,
                )
                .limit(1)
            ).first()
            if due is None:
                return False
            box.ring_due_at = now
            box.updated_at = now
            return True

        return run_write_transaction(self._write_session, "nudge_doorbell", write)

    # ── Reply deadlines ───────────────────────────────

    def overdue_replies(self, now: int, *, limit: int = 100) -> list[OverdueReply]:
        """Sends in every workspace whose reply deadline passed by *now* without a reply."""
        with self._session("discover_overdue_replies") as session:
            rows = session.execute(
                select(
                    SqlAssistantMail.workspace_id,
                    SqlAssistantMail.owner_user_id,
                    SqlAssistantMail.seq,
                    SqlAssistantMail.reply_due_at,
                )
                .where(SqlAssistantMail.reply_due_at <= now)
                .order_by(SqlAssistantMail.reply_due_at)
                .limit(limit)
            ).all()
            return [OverdueReply(ws, owner, seq, due) for ws, owner, seq, due in rows]

    def notice_overdue(
        self,
        owner: str,
        seq: int,
        *,
        observed_due_at: int,
        text_for: Callable[[AssistantMail], str],
    ) -> InboundResult | None:
        """Close an overdue send's deadline and write its "no reply yet" notice together.

        :param observed_due_at: The deadline the sweeper saw; another replica that
            already handled it leaves nothing to do.
        :param text_for: Builds the notice's text from the send.
        :returns: The notice, or ``None`` when the deadline was already handled.
        """
        now = self._clock()

        def write(session: Session) -> InboundResult | None:
            box = self._lock_mailbox(session, owner, now)
            send = session.get(
                SqlAssistantMail, (current_workspace_id(), owner, seq), with_for_update=True
            )
            if send is None or send.reply_due_at != observed_due_at:
                return None
            send.reply_due_at = None
            key = f"no_reply:{seq}"
            if self._by_dedupe_key(session, owner, key) is not None:
                return None
            row = self._insert(
                session,
                box,
                kind="notice",
                thread_id=send.thread_id,
                counterpart_session_id=send.counterpart_session_id,
                content={
                    "text": text_for(_to_mail(send)),
                    "reason": "no_reply",
                    "pending_id": (send.content or {}).get("pending_id"),
                },
                now=now,
                dedupe_key=key,
            )
            return InboundResult(seq=row.seq, thread_id=row.thread_id)

        return run_write_transaction(self._write_session, "append_overdue_notice", write)
