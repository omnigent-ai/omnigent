"""Otto's mailbox service: inbound mail, delivery notices, and the doorbell sweeper.

Everything addressed to a person's assistant that isn't the person lands in the
mailbox (:class:`~omnigent.stores.assistant_mail_store.AssistantMailStore`). The
doorbell wakes the assistant with one fixed hidden line, never the mail itself;
the mail reaches the model only through ``assistant_mail``, which marks it read.

The sweeper looks at every mailbox whose ``ring_due_at`` has come, one replica at a
time (the store's claim is a compare-and-set):

- nothing unread and due → schedule the next ring, if any;
- the assistant is busy (a turn running, or an approval or question open) → look
  again in :data:`BUSY_RECHECK_SECONDS`, without counting a ring;
- otherwise ring. A ring that isn't read is retried after
  :data:`RE_RING_AFTER_SECONDS`; after :data:`MAX_RINGS` rings the assistant is
  marked unreachable, which puts "Otto couldn't be reached" in Needs you, and a
  probe rings once every :data:`UNREACHABLE_PROBE_SECONDS` until a read clears it.

The same loop writes "no reply yet" notices for sends whose reply deadline passed.
Nothing is ever resent on the assistant's behalf.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.entities.assistant_mail import (
    AssistantMail,
    DueMailbox,
    InboundResult,
    MailKind,
    MailSender,
    OverdueReply,
)
from omnigent.server.assistant_sessions import AssistantSessions, NoAssistantSessions
from omnigent.server.assistant_settings import notifications_settings, valid_timezone
from omnigent.server.assistant_suggestions import (
    SWEEP_EVERY_SECONDS as SUGGESTIONS_SWEEP_SECONDS,
)
from omnigent.server.assistant_suggestions import AssistantSuggestions
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.assistant_mail_store import AssistantMailStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore

_logger = logging.getLogger(__name__)

# The doorbell: a fixed, hidden line. The mail itself never rides in it.
DOORBELL_TEXT = "You have new mail. Read it with assistant_mail."
SWEEP_INTERVAL_SECONDS = 5.0
# A ring that hasn't finished in this long (a sandbox slow to wake, say) is given up
# and counted as unanswered, so it always ends inside its claim.
RING_TIMEOUT_SECONDS = 300
# A claimed doorbell comes back to the sweeper after this, should its replica die.
CLAIM_LEASE_SECONDS = RING_TIMEOUT_SECONDS + 120
BUSY_RECHECK_SECONDS = 15
# A running status unchanged this long is taken as stale, so it can't hold rings forever.
BUSY_STALE_SECONDS = 30 * 60
NO_SESSION_RECHECK_SECONDS = 3600
# How long each ring may go unread before the next: the first ring and three re-rings.
RE_RING_AFTER_SECONDS = (600, 1200, 2400, 2400)
MAX_RINGS = len(RE_RING_AFTER_SECONDS)
UNREACHABLE_PROBE_SECONDS = 3600
_SWEEP_PAGE = 100

# Rings the assistant's session: ``(session_id, owner) -> accepted``.
Ring = Callable[[str, str], Awaitable[bool]]
# Whether a session has a turn running or an approval or question open.
IsBusy = Callable[[str], Awaitable[bool]]
# The host a session is bound to, or ``None``.
SessionHost = Callable[[str], Awaitable[str | None]]
# A Needs-you item's title: the first line of the person's words, this long at most.
_ITEM_TITLE_CHARS = 200


def reminder_item(reminder: AssistantMail) -> dict[str, Any]:
    """A due reminder as a Needs-you item, titled with the person's own words."""
    first_line = reminder.text.strip().splitlines()[0] if reminder.text.strip() else "Reminder"
    return {
        "kind": "reminder",
        "title": first_line[:_ITEM_TITLE_CHARS],
        "text": reminder.text,
        "seq": reminder.seq,
        "due_at": reminder.deliver_at,
        "timezone": reminder.timezone,
        "created_at": reminder.created_at,
    }


# Where a mailbox Needs-you item takes the person: Otto's page.
NEEDS_YOU_HREF = "/otto"


def needs_you_items(store: AssistantMailStore, owner: str) -> list[dict[str, Any]]:
    """The mailbox's Needs-you items for *owner*, read from the database alone.

    Due reminders, in the person's own words, from their ``deliver_at`` until marked
    done; and "Otto couldn't be reached" while the doorbell has given up. Neither needs
    a runner, so both show on time while the assistant's host is asleep. Shaped like the
    Needs-you list's items (``id``, ``kind``, ``title``, ``where``, ``waiting_since``,
    ``href``, ``refs``), so its ``reminder`` and ``unreachable`` readers can return them
    as they are.
    Blocking: call it from a worker thread when on the event loop.
    """
    items = [
        {
            "id": f"reminder:{reminder.seq}",
            "kind": "reminder",
            "title": reminder_item(reminder)["title"],
            "where": None,
            "waiting_since": reminder.deliver_at,
            "href": NEEDS_YOU_HREF,
            "refs": {"mail_seq": str(reminder.seq)},
        }
        for reminder in store.reminders(owner, due=True)
    ]
    state = store.doorbell(owner)
    if state is not None and state.unreachable_at is not None:
        items.append(
            {
                "id": "assistant_unreachable",
                "kind": "unreachable",
                "title": "Otto couldn't be reached",
                "where": None,
                "waiting_since": state.unreachable_at,
                "href": NEEDS_YOU_HREF,
                "refs": {"session": state.session_id} if state.session_id else {},
            }
        )
    return items


class RingDeferred(Exception):
    """The session turned busy while its runner was woken; hold the ring, don't count it."""


def doorbell_event() -> SessionEventInput:
    """The doorbell: a hidden user message, so it starts a turn but never renders."""
    return SessionEventInput(
        type="message",
        data={
            "role": "user",
            "is_meta": True,
            "content": [{"type": "input_text", "text": DOORBELL_TEXT}],
        },
    )


def notice_time(epoch_seconds: int, zone: ZoneInfo | None, *, now: int) -> str:
    """A notice's clock time, like ``7:51 PM``, in the person's zone, else marked UTC.

    A time on another day than *now* gets its date, like ``Dec 8, 7:51 PM``.
    """
    moment = datetime.fromtimestamp(epoch_seconds, zone or UTC)
    text = moment.strftime("%I:%M %p").lstrip("0")
    if moment.date() != datetime.fromtimestamp(now, zone or UTC).date():
        text = f"{moment:%b} {moment.day}, {text}"
    return text if zone is not None else f"{text} UTC"


def _session_named(target: AssistantMail | None, *, start: bool) -> str:
    """How a notice names the session Otto wrote to: its title, else a description."""
    if target is not None and target.sender.name:
        return f"{'The' if start else 'the'} session “{target.sender.name}”"
    return "The session Otto messaged" if start else "another session"


def refused_notice_text(target_session_id: str, reason: str, detail: str | None) -> str:
    """A refused send's notice: what failed, and that nothing will be resent."""
    if reason == "archived":
        what = (
            f"Your message to session {target_session_id} wasn't sent: that session is archived."
        )
    else:
        what = f"Your message to session {target_session_id} wasn't sent"
        what += f": {detail}" if detail else "."
    return f"{what} Nothing was resent. Offer the person a resend if it still matters."


def undelivered_notice_text(send: AssistantMail | None, zone: ZoneInfo | None, now: int) -> str:
    """The relay's "not delivered" notice for one of the assistant's sends.

    Written for the person; the thread, session and pending ID are the row's own fields.
    """
    sent = f" from {notice_time(send.created_at, zone, now=now)}" if send is not None else ""
    return (
        f"Otto's message{sent} to {_session_named(send, start=False)} never reached its "
        "agent, and Otto didn't resend it."
    )


def overdue_notice_text(send: AssistantMail, zone: ZoneInfo | None, now: int) -> str:
    """The "no reply yet" notice for a send whose deadline passed.

    Written for the person; the thread and session are the row's own fields.
    """
    sent = notice_time(send.created_at, zone, now=now)
    text = f"{_session_named(send, start=True)} hasn't replied to Otto's message from {sent}."
    if send.reply_by:
        due = notice_time(send.reply_by, zone, now=now)
        return f"{text} It was due by {due}, and Otto didn't resend it."
    return f"{text} Otto didn't resend it."


class AssistantMailbox:
    """The server side of Otto's mailbox: what writes to it and what rings for it."""

    def __init__(
        self,
        store: AssistantMailStore,
        *,
        sessions: Callable[[], AssistantSessions],
        ring: Ring,
        is_busy: IsBusy,
        session_host: SessionHost | None = None,
        profiles: AssistantProfileStore | None = None,
        clock: Callable[[], int] = now_epoch,
    ) -> None:
        """
        :param sessions: Returns the installed :class:`AssistantSessions`; read on every
            use, so the implementation can be swapped after startup.
        :param ring: Sends the doorbell to a session.
        :param is_busy: Whether a session is busy and must not be rung yet.
        :param session_host: The host a session runs on, for ringing when it reconnects.
        :param profiles: Otto's settings, for the time zone notices are written in.
        :param clock: Unix epoch seconds; tests pass a fake.
        """
        self.store = store
        self._sessions = sessions
        self._ring = ring
        self._is_busy = is_busy
        self._session_host = session_host
        self._profiles = profiles
        self._clock = clock
        self._task: asyncio.Task[None] | None = None
        # Writes each person's morning brief and nudges; set once its sources are wired.
        self.suggestions: AssistantSuggestions | None = None
        self._suggestions_task: asyncio.Task[None] | None = None

    @property
    def sessions(self) -> AssistantSessions:
        return self._sessions() or NoAssistantSessions()

    def owner_zone(self, owner: str) -> ZoneInfo | None:
        """The time zone *owner* set for Otto, or ``None`` when unset or unreadable."""
        if self._profiles is None:
            return None
        settings = notifications_settings(self._profiles.get_settings(owner))
        name = settings["quiet_hours"].get("timezone")
        return ZoneInfo(name) if valid_timezone(name) else None

    # ── Writes from the rest of the server ─────────────

    async def deliver_inbound(
        self,
        owner: str,
        sender_session_id: str,
        text: str,
        *,
        kind: MailKind = "message",
        refs: Sequence[dict[str, Any]] | None = None,
        thread_id: str | None = None,
        sender_name: str | None = None,
        sender_project_id: str | None = None,
    ) -> InboundResult:
        """Put a message another session sent the owner's assistant in its mailbox.

        Called where session messages to the assistant are diverted, instead of
        queuing a chat turn. The caller has already verified the sender is the
        owner's session. A sender over its hourly limit is held, not refused.
        """
        sender = MailSender(
            session_id=sender_session_id, name=sender_name, project_id=sender_project_id
        )
        result = await asyncio.to_thread(
            self.store.append_inbound,
            owner,
            sender,
            text,
            kind=kind,
            refs=refs,
            thread_id=thread_id,
        )
        if result.held:
            _logger.info(
                "Held a message from session %s for %s's assistant: over the hourly limit",
                sender_session_id,
                owner,
            )
        return result

    async def notice_refused_send(
        self,
        owner: str,
        *,
        send: AssistantMail,
        reason: str,
        detail: str | None,
    ) -> InboundResult:
        """Write the notice for a send that was refused before anything was queued."""
        target = send.sender.session_id or ""
        return await asyncio.to_thread(
            self.store.append_notice,
            owner,
            reason=reason,
            text=refused_notice_text(target, reason, detail),
            dedupe_key=f"refused:{send.seq}",
            counterpart_session_id=send.sender.session_id,
            thread_id=send.thread_id,
        )

    async def notice_undelivered(
        self, owner: str, *, target_session_id: str, pending_id: str
    ) -> InboundResult:
        """Write the notice for a queued send the relay settled as never delivered."""

        def write() -> InboundResult:
            zone, now = self.owner_zone(owner), self._clock()
            return self.store.notice_undelivered(
                owner,
                pending_id=pending_id,
                target_session_id=target_session_id,
                text_for=lambda send: undelivered_notice_text(send, zone, now),
            )

        return await asyncio.to_thread(write)

    async def mark_told(self, owner: str, seqs: Sequence[int]) -> int:
        """Record that the assistant told the person about these mail rows.

        Called when ``tell_person`` names rows in its refs. Rows that aren't the owner's
        inbound mail are ignored.

        :returns: How many rows were marked.
        """
        return await asyncio.to_thread(self.store.note_told, owner, seqs, status="told")

    async def record_action(
        self,
        owner: str,
        text: str,
        *,
        refs: Sequence[dict[str, Any]] | None = None,
        thread_id: str | None = None,
        counterpart_session_id: str | None = None,
    ) -> AssistantMail:
        """Record something the assistant did for *owner*, for their Activity log.

        Called by the assistant's write tools once a write succeeds.
        """
        return await asyncio.to_thread(
            self.store.record_action,
            owner,
            text=text,
            refs=refs,
            thread_id=thread_id,
            counterpart=MailSender(session_id=counterpart_session_id)
            if counterpart_session_id
            else None,
        )

    async def needs_you(self, owner: str) -> list[dict[str, Any]]:
        """The mailbox's Needs-you items for *owner*; see :func:`needs_you_items`."""
        return await asyncio.to_thread(needs_you_items, self.store, owner)

    async def remind(
        self, owner: str, *, text: str, deliver_at: int, timezone: str | None = None
    ) -> tuple[AssistantMail, bool]:
        """Save a reminder for *owner*; see :meth:`AssistantMailStore.add_reminder`."""
        return await asyncio.to_thread(
            self.store.add_reminder, owner, text=text, deliver_at=deliver_at, timezone=timezone
        )

    async def host_connected(self, owner: str | None, host_id: str) -> None:
        """Ring the owner's assistant at once if it runs on *host_id*, which just came back.

        A ring that failed while the host slept is otherwise retried only after its
        backoff, or by the hourly probe once the doorbell gave up.
        """
        if owner is None:
            return
        session_id = await asyncio.to_thread(self.sessions.session_for, owner)
        if session_id is None or self._session_host is None:
            return
        if await self._session_host(session_id) != host_id:
            return
        if await asyncio.to_thread(self.store.nudge_doorbell, owner):
            _logger.info("%s's assistant host %s is back; ringing for unread mail", owner, host_id)

    # ── The sweeper ───────────────────────────────────

    def start(self) -> None:
        """Run the sweeper, and the brief and nudge sweep beside it, until :meth:`stop`.

        They run as separate tasks, so a slow nudge sweep never holds a doorbell back.
        """
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="assistant-mailbox-sweeper")
        if self._suggestions_task is None and self.suggestions is not None:
            self._suggestions_task = asyncio.create_task(
                self._run_suggestions(self.suggestions), name="assistant-suggestions-sweeper"
            )

    async def stop(self) -> None:
        tasks = [task for task in (self._task, self._suggestions_task) if task is not None]
        self._task = self._suggestions_task = None
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    @staticmethod
    async def _run_suggestions(suggestions: AssistantSuggestions) -> None:
        while True:
            try:
                await suggestions.sweep()
            except Exception:
                _logger.exception("The brief and nudge sweep failed; it will run again")
            await asyncio.sleep(SUGGESTIONS_SWEEP_SECONDS)

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                _logger.exception("The assistant mailbox sweep failed; it will run again")
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

    async def tick(self) -> None:
        """One sweep: due doorbells, then overdue replies."""
        now = self._clock()
        for due in await asyncio.to_thread(self.store.due_mailboxes, now, limit=_SWEEP_PAGE):
            try:
                await self._look(due)
            except Exception:
                _logger.exception(
                    "Could not ring %s's assistant; the sweep will retry", due.owner_user_id
                )
        overdue = await asyncio.to_thread(self.store.overdue_replies, now, limit=_SWEEP_PAGE)
        for reply in overdue:
            try:
                await self._notice_overdue(reply)
            except Exception:
                _logger.exception(
                    "Could not write the overdue-reply notice for %s's send %s",
                    reply.owner_user_id,
                    reply.seq,
                )

    async def _look(self, due: DueMailbox) -> None:
        with workspace_scope(due.workspace_id):
            await self._look_in_scope(due)

    async def _look_in_scope(self, due: DueMailbox) -> None:
        owner = due.owner_user_id
        claim = await asyncio.to_thread(
            self.store.claim_doorbell,
            owner,
            observed_due_at=due.ring_due_at,
            lease_seconds=CLAIM_LEASE_SECONDS,
        )
        if claim is None:
            return

        async def release(**changes: Any) -> None:
            await asyncio.to_thread(
                self.store.release_doorbell, owner, claimed_at=claim.claimed_at, **changes
            )

        now = claim.claimed_at
        if not claim.has_due:
            await release(ring_due_at=None)
            return
        attempts = claim.before.ring_attempts
        unreachable = claim.before.unreachable_at is not None
        if attempts >= MAX_RINGS and not unreachable:
            _logger.warning(
                "%s's assistant didn't answer %d rings; marking it unreachable", owner, attempts
            )
            await release(ring_due_at=now + UNREACHABLE_PROBE_SECONDS, unreachable=True)
            return
        session_id = await asyncio.to_thread(self.sessions.session_for, owner)
        if session_id is None:
            await release(ring_due_at=now + NO_SESSION_RECHECK_SECONDS)
            return
        if await self._is_busy(session_id):
            await release(ring_due_at=now + BUSY_RECHECK_SECONDS)
            return
        try:
            accepted = await asyncio.wait_for(
                self._ring(session_id, owner), timeout=RING_TIMEOUT_SECONDS
            )
        except RingDeferred:
            await release(ring_due_at=self._clock() + BUSY_RECHECK_SECONDS)
            return
        except TimeoutError:
            _logger.warning("Ringing %s's assistant timed out", owner)
            accepted = False
        except Exception:
            _logger.warning("Ringing %s's assistant failed", owner, exc_info=True)
            accepted = False
        attempts = min(attempts + 1, MAX_RINGS)
        wait = UNREACHABLE_PROBE_SECONDS if unreachable else RE_RING_AFTER_SECONDS[attempts - 1]
        await release(
            ring_due_at=self._clock() + wait,
            ring_attempts=attempts,
            in_flight=accepted,
            session_id=session_id,
        )

    async def _notice_overdue(self, reply: OverdueReply) -> None:
        def write() -> None:
            owner = reply.owner_user_id
            zone, now = self.owner_zone(owner), self._clock()
            self.store.notice_overdue(
                owner,
                reply.seq,
                observed_due_at=reply.reply_due_at,
                text_for=lambda send: overdue_notice_text(send, zone, now),
            )

        with workspace_scope(reply.workspace_id):
            await asyncio.to_thread(write)


def make_session_busy_check(
    conversation_store: Any, *, clock: Callable[[], int] = now_epoch
) -> IsBusy:
    """Busy as the scheduler means it: a turn running, or an approval or question open.

    A session that still shows a turn running but hasn't changed in
    :data:`BUSY_STALE_SECONDS` isn't held for: its status is likely stale, and holding
    would keep the doorbell from ever counting a ring. An open approval or question
    always holds, since a ring must never land on it.
    """
    from omnigent.server.routes._sessions.helpers import _session_status_from_cache

    async def is_busy(session_id: str) -> bool:
        activity = await asyncio.to_thread(conversation_store.get_session_activity, [session_id])
        session = activity.get(session_id)
        if session is None:
            return False
        if session.runner_id is not None and session.pending_elicitation_count:
            return True
        running = _session_status_from_cache(session_id, session.live_status) == "running"
        return running and clock() - session.updated_at < BUSY_STALE_SECONDS

    return is_busy


def make_session_host(conversation_store: Any) -> SessionHost:
    """Read the host a session is bound to."""

    async def session_host(session_id: str) -> str | None:
        conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        return conversation.host_id if conversation is not None else None

    return session_host


def make_runner_ring(
    *,
    app_state: Any,
    conversation_store: Any,
    agent_store: Any,
    runner_router: Any,
    file_store: Any,
    artifact_store: Any,
    is_busy: IsBusy | None = None,
) -> Ring:
    """Ring a session the way a durable timer wakes one.

    Wakes the runner through the ladder a message uses (live runner, relaunch on its
    host, or wake its managed sandbox), checks the doorbell against the session's
    input policies as a timer's wake is checked, and sends it as a hidden message.
    A refusal anywhere returns ``False`` rather than leaving a note in the chat; the
    sweeper counts it as an unanswered ring.

    :param is_busy: Checked again just before sending, since waking can take a while.
    :raises RingDeferred: The session turned busy before the doorbell went in.
    """

    async def ring(session_id: str, owner: str) -> bool:
        from omnigent.server.routes.sessions import (
            _build_actor,
            _dispatch_session_event_to_runner,
            _ensure_runner_session_initialized,
            _evaluate_input_policy,
            ensure_runner_connected,
        )

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or conv.archived:
            return False
        event = doorbell_event()
        if conv.agent_id is not None and agent_store is not None:
            verdict = await _evaluate_input_policy(
                None,
                conv.id,
                conv,
                event,
                conversation_store,
                agent_store,
                runner_router,
                actor=_build_actor(owner),
                file_store=file_store,
                artifact_store=artifact_store,
            )
            if verdict is not None:
                _logger.warning(
                    "A policy refused the doorbell for session %s: %s",
                    session_id,
                    verdict.get("reason"),
                )
                return False
        runner_client, conv = await ensure_runner_connected(
            session_id=conv.id,
            conv=conv,
            app_state=app_state,
            conversation_store=conversation_store,
            runner_router=runner_router,
            unattended=True,
        )
        if runner_client is None:
            return False
        # Every ring re-sends session-init, so the runner holds the current credential.
        await _ensure_runner_session_initialized(
            conv.id, conv, runner_client, conversation_store, credentials_state=app_state
        )
        if is_busy is not None and await is_busy(conv.id):
            raise RingDeferred(conv.id)
        result = await _dispatch_session_event_to_runner(
            conv.id,
            conv,
            event,
            conversation_store,
            runner_client,
            agent_name=None,
            file_store=file_store,
            artifact_store=artifact_store,
            created_by=owner,
            runner_router=runner_router,
        )
        return bool(result.accepted)

    return ring
