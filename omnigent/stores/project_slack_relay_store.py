"""Durable relay state for a project's Slack link, kept out of any agent's history.

The watcher is stateless between runs. Everything it needs to resume lives here:
the channel cursor, which messages were already handled, which threads the
project is talking in, and the replies waiting to be posted. Delivery to the
Lead happens between :meth:`SlackRelayStore.classify` and
:meth:`SlackRelayStore.commit`, keyed on each message's ts, so a crash in between
redelivers instead of losing a message, and the session queue drops the repeat.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlProjectSlackBinding,
    SqlProjectSlackMessage,
    SqlProjectSlackOutbox,
    SqlProjectSlackThread,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError

OPEN_THREADS_MAX = 50
# Watchers send this author when Slack's privacy filter hid a reply's user ID.
ANONYMOUS_AUTHOR = "unknown"
THREAD_OPEN_SECONDS = 7 * 24 * 3600
BATCH_LIMIT = 40
REPLY_LEASE_SECONDS = 300
REPLY_ATTEMPTS_MAX = 3
# A queued post or reply someone withdrew before it went out; it's never leased again.
CANCELLED = "cancelled"
# An outbox row for the Lead's new top-level post, which has no thread until it's posted.
# Not a Slack ts, so no thread's worker ever leases it.
TOP_LEVEL_POST = "top-level"
# A tracked thread's root author when that root is the Lead's own post, posted as the bot.
LEAD_POST_AUTHOR = "lead-post"
# A posted Lead post the Lead asked to delete: queued, leased by the watcher, gone, or kept
# after the delete failed. Older servers lease only pending, claimed and uncertain items, so
# none of these is ever posted again after a rollback.
DELETE_PENDING = "delete_pending"
DELETE_CLAIMED = "delete_claimed"
DELETED = "deleted"
DELETE_FAILED = "delete_failed"
DELETE_STATES = frozenset({DELETE_PENDING, DELETE_CLAIMED, DELETED, DELETE_FAILED})
# Refusals that a retry can't fix: someone replied in the post's thread, or Slack says the
# message isn't one the bot may delete.
FINAL_DELETE_REFUSALS = frozenset({"has_replies", "cant_delete_message"})


def _ts_key(ts: str) -> tuple[int, int]:
    seconds, _, fraction = ts.partition(".")
    try:
        return int(seconds), int(fraction or 0)
    except ValueError:
        return 0, 0


def newer(left: str | None, right: str | None) -> str | None:
    """The later of two Slack timestamps."""
    if left is None:
        return right
    if right is None:
        return left
    return left if _ts_key(left) >= _ts_key(right) else right


@dataclass(frozen=True)
class SlackEvent:
    ts: str
    thread_ts: str
    user: str
    user_name: str
    text: str
    permalink: str
    mentioned: bool


@dataclass(frozen=True)
class RelayReply:
    id: str
    thread_ts: str
    text: str
    check_first: bool
    created_at: int = 0


@dataclass(frozen=True)
class LeasedDelete:
    """A posted Lead post the watcher is to delete, by its Slack ts."""

    id: str
    slack_ts: str
    check_first: bool


@dataclass(frozen=True)
class OutboxItem:
    """Where one queued Slack post or reply stands."""

    id: str
    thread_ts: str
    state: str
    attempts: int
    slack_ts: str | None
    last_error: str | None
    created_at: int
    updated_at: int
    # The text as queued for Slack, footer included.
    text: str = ""

    @property
    def is_post(self) -> bool:
        return self.thread_ts == TOP_LEVEL_POST

    @property
    def went_out(self) -> bool:
        """Whether it was posted in Slack, whether or not it was later deleted."""
        return self.state == "posted" or self.state in DELETE_STATES


def _outbox_item(row: SqlProjectSlackOutbox) -> OutboxItem:
    return OutboxItem(
        row.id,
        row.thread_ts,
        row.state,
        row.attempts,
        row.slack_ts,
        row.last_error,
        row.created_at,
        row.updated_at,
        row.text or "",
    )


class SlackRelayStore:
    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.project_slack_relay_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.project_slack_relay_store", immediate=True
        )

    def state(
        self, binding_id: str, *, after: str | None = None, paged: bool = False
    ) -> dict[str, Any]:
        """What the watcher reads first: its cursor and the threads to re-read."""
        with self._session("read_slack_relay_state") as session:
            binding = session.get(SqlProjectSlackBinding, (current_workspace_id(), binding_id))
            threads = session.scalars(
                select(SqlProjectSlackThread)
                .where(
                    SqlProjectSlackThread.workspace_id == current_workspace_id(),
                    SqlProjectSlackThread.binding_id == binding_id,
                    *(
                        [SqlProjectSlackThread.thread_ts > (after or "")]
                        if paged
                        else [
                            SqlProjectSlackThread.updated_at >= now_epoch() - THREAD_OPEN_SECONDS
                        ]
                    ),
                )
                .order_by(
                    SqlProjectSlackThread.thread_ts
                    if paged
                    else SqlProjectSlackThread.updated_at.desc()
                )
                .limit(OPEN_THREADS_MAX + 1)
            ).all()
            page = threads[:OPEN_THREADS_MAX]
            pending_threads = set(
                session.scalars(
                    select(SqlProjectSlackOutbox.thread_ts).where(
                        SqlProjectSlackOutbox.workspace_id == current_workspace_id(),
                        SqlProjectSlackOutbox.binding_id == binding_id,
                        SqlProjectSlackOutbox.thread_ts.in_([thread.thread_ts for thread in page]),
                        SqlProjectSlackOutbox.state.in_(("pending", "claimed", "uncertain")),
                    )
                ).all()
            )
            return {
                "cursor": binding.channel_cursor if binding is not None else None,
                "created_at": binding.created_at if binding is not None else None,
                "sync_cursor": binding.thread_sync_cursor if binding is not None else None,
                "threads": [
                    {
                        "thread_ts": thread.thread_ts,
                        "last_seen_ts": thread.last_seen_ts,
                        "worker_session_id": thread.worker_session_id,
                        "has_pending_replies": thread.thread_ts in pending_threads,
                        "lead_post": thread.root_user == LEAD_POST_AUTHOR,
                    }
                    for thread in page
                ],
                "batch_limit": BATCH_LIMIT,
                "next_cursor": page[-1].thread_ts
                if paged and len(threads) > OPEN_THREADS_MAX
                else None,
            }

    def checkpoint_sync(self, binding_id: str, cursor: str | None) -> None:
        """Save a manager's batch position so a restart doesn't starve later threads."""

        def write(session: Session) -> None:
            binding = session.get(SqlProjectSlackBinding, (current_workspace_id(), binding_id))
            if binding is not None:
                binding.thread_sync_cursor = cursor

        run_write_transaction(self._session_immediate, "checkpoint_slack_thread_sync", write)

    def register_worker(
        self,
        binding_id: str,
        thread_ts: str,
        session_id: str,
        *,
        expected_session_id: str | None = None,
    ) -> str:
        """Assign a thread's transport worker without overwriting a concurrent registration."""

        def write(session: Session) -> str:
            row = session.scalar(
                select(SqlProjectSlackThread)
                .where(
                    SqlProjectSlackThread.workspace_id == current_workspace_id(),
                    SqlProjectSlackThread.binding_id == binding_id,
                    SqlProjectSlackThread.thread_ts == thread_ts,
                )
                .with_for_update()
            )
            if row is None:
                raise OmnigentError("No such Slack thread", code=ErrorCode.NOT_FOUND)
            if row.worker_session_id not in (None, session_id, expected_session_id):
                raise OmnigentError(
                    "This thread already has a transport worker", code=ErrorCode.CONFLICT
                )
            row.worker_session_id = session_id
            return session_id

        return run_write_transaction(
            self._session_immediate, "register_slack_thread_worker", write
        )

    def classify(
        self, binding_id: str, events: list[SlackEvent]
    ) -> tuple[list[SlackEvent], list[SlackEvent]]:
        """Split *events* into ones to hand the Lead and ones to skip.

        A message is handed on once: when it ``@``-mentions omni, or replies in a
        thread the project is already talking in. Repeats and chatter are skipped.
        """
        with self._session("classify_slack_events") as session:
            done = set(
                session.scalars(
                    select(SqlProjectSlackMessage.message_ts).where(
                        SqlProjectSlackMessage.workspace_id == current_workspace_id(),
                        SqlProjectSlackMessage.binding_id == binding_id,
                        SqlProjectSlackMessage.message_ts.in_([event.ts for event in events]),
                    )
                ).all()
            )
            known = set(
                session.scalars(
                    select(SqlProjectSlackThread.thread_ts).where(
                        SqlProjectSlackThread.workspace_id == current_workspace_id(),
                        SqlProjectSlackThread.binding_id == binding_id,
                        SqlProjectSlackThread.thread_ts.in_([event.thread_ts for event in events]),
                    )
                ).all()
            )
        deliver: list[SlackEvent] = []
        skip: list[SlackEvent] = []
        seen: set[str] = set()
        for event in sorted(events, key=lambda item: _ts_key(item.ts)):
            if event.ts in done or event.ts in seen:
                continue
            seen.add(event.ts)
            if event.mentioned or event.thread_ts in known:
                deliver.append(event)
                known.add(event.thread_ts)
            else:
                skip.append(event)
        return deliver, skip

    def commit(
        self,
        binding_id: str,
        *,
        delivered: list[SlackEvent],
        skipped: list[SlackEvent],
        outcome_for: dict[str, str] | None = None,
        cursor: str | None,
    ) -> None:
        """Record handled messages, update their threads, and advance the cursor."""
        now = now_epoch()
        outcomes = outcome_for or {}

        def write(session: Session) -> None:
            workspace = current_workspace_id()
            for event in [*delivered, *skipped]:
                if session.get(SqlProjectSlackMessage, (workspace, binding_id, event.ts)) is None:
                    session.add(
                        SqlProjectSlackMessage(
                            workspace_id=workspace,
                            binding_id=binding_id,
                            message_ts=event.ts,
                            outcome=outcomes.get(
                                event.ts, "delivered" if event in delivered else "ignored"
                            ),
                            created_at=now,
                        )
                    )
            for event in delivered:
                if outcomes.get(event.ts, "delivered") != "delivered":
                    continue
                thread = session.get(
                    SqlProjectSlackThread, (workspace, binding_id, event.thread_ts)
                )
                if thread is None:
                    session.add(
                        SqlProjectSlackThread(
                            workspace_id=workspace,
                            binding_id=binding_id,
                            thread_ts=event.thread_ts,
                            root_user=event.user,
                            request_ts=event.ts,
                            last_seen_ts=event.ts,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    session.flush()
                else:
                    thread.request_ts = newer(thread.request_ts, event.ts) or event.ts
                    thread.last_seen_ts = newer(thread.last_seen_ts, event.ts) or event.ts
                    thread.updated_at = now
            if cursor is not None:
                binding = session.get(SqlProjectSlackBinding, (workspace, binding_id))
                if binding is not None:
                    binding.channel_cursor = newer(binding.channel_cursor, cursor)

        run_write_transaction(self._session_immediate, "commit_slack_events", write)

    def thread(self, binding_id: str, thread_ts: str) -> SqlProjectSlackThread | None:
        with self._session("get_slack_thread") as session:
            row = session.get(
                SqlProjectSlackThread, (current_workspace_id(), binding_id, thread_ts)
            )
            if row is not None:
                session.expunge(row)
            return row

    def enqueue_reply(
        self,
        binding_id: str,
        thread_ts: str,
        render: Any,
        *,
        ticket_id: str | None = None,
        needs_response: bool = False,
    ) -> str:
        """Queue a reply for *thread_ts*; returns its id.

        ``render(reply_id, mention_user)`` builds the Slack text; *mention_user*
        is the thread's root author when the reply *needs_response* from them,
        at most once per new request, else ``None``.

        :raises OmnigentError: ``NOT_FOUND`` when the project isn't in that thread.
        """
        now = now_epoch()
        reply_id = uuid.uuid4().hex

        def write(session: Session) -> str:
            workspace = current_workspace_id()
            thread = session.get(SqlProjectSlackThread, (workspace, binding_id, thread_ts))
            if thread is None:
                raise OmnigentError(
                    "That Slack thread isn't one this project was asked in",
                    code=ErrorCode.NOT_FOUND,
                )
            mention = None
            # A hidden root author can't be tagged, nor the bot behind the Lead's own post;
            # a hidden author's next real request still can be.
            if (
                needs_response
                and thread.root_user not in (ANONYMOUS_AUTHOR, LEAD_POST_AUTHOR)
                and thread.mentioned_request_ts != thread.request_ts
            ):
                mention = thread.root_user
                thread.mentioned_request_ts = thread.request_ts
            if ticket_id is not None:
                thread.ticket_id = ticket_id
            thread.updated_at = now
            session.add(
                SqlProjectSlackOutbox(
                    workspace_id=workspace,
                    id=reply_id,
                    binding_id=binding_id,
                    thread_ts=thread_ts,
                    text=render(reply_id, mention),
                    state="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            return reply_id

        return run_write_transaction(self._session_immediate, "enqueue_slack_reply", write)

    def enqueue_post(self, binding_id: str, render: Any) -> str:
        """Queue the Lead's new top-level post in the linked channel; returns its id.

        ``render(post_id)`` builds the Slack text. Once posted, the ack tracks it as a thread.
        """
        now = now_epoch()
        post_id = uuid.uuid4().hex

        def write(session: Session) -> str:
            session.add(
                SqlProjectSlackOutbox(
                    workspace_id=current_workspace_id(),
                    id=post_id,
                    binding_id=binding_id,
                    thread_ts=TOP_LEVEL_POST,
                    text=render(post_id),
                    state="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            return post_id

        return run_write_transaction(self._session_immediate, "enqueue_slack_lead_post", write)

    def claim_posts(self, binding_id: str, *, limit: int = 5) -> list[RelayReply]:
        """Lease the Lead's top-level posts waiting to be posted, like :meth:`claim_replies`."""
        return self.claim_replies(binding_id, limit=limit, thread_ts=TOP_LEVEL_POST)

    def lead_post_text(self, binding_id: str, thread_ts: str) -> str | None:
        """The text of the Lead's post that started *thread_ts*, or ``None`` for other threads."""
        with self._session("get_slack_lead_post") as session:
            return session.scalar(
                select(SqlProjectSlackOutbox.text).where(
                    SqlProjectSlackOutbox.workspace_id == current_workspace_id(),
                    SqlProjectSlackOutbox.binding_id == binding_id,
                    SqlProjectSlackOutbox.thread_ts == TOP_LEVEL_POST,
                    SqlProjectSlackOutbox.slack_ts == thread_ts,
                )
            )

    def is_lead_post(self, binding_id: str, reply_id: str) -> bool:
        with self._session("get_slack_outbox_kind") as session:
            row = session.get(SqlProjectSlackOutbox, (current_workspace_id(), reply_id))
            return (
                row is not None
                and row.binding_id == binding_id
                and row.thread_ts == TOP_LEVEL_POST
            )

    def outbox_item(self, binding_id: str, item_id: str) -> OutboxItem | None:
        """One queued post or reply of this link, posted or not."""
        with self._session("get_slack_outbox_item") as session:
            row = session.get(SqlProjectSlackOutbox, (current_workspace_id(), item_id))
            return _outbox_item(row) if row is not None and row.binding_id == binding_id else None

    def unsent(
        self, binding_id: str, *, thread_ts: str | None = None, limit: int = 20
    ) -> list[OutboxItem]:
        """This link's posts and replies not yet posted, oldest first; failed ones included.

        Cancelled ones are left out: they will never go out, and nobody waits on them. So are
        posts the Lead asked to delete, which went out; :meth:`pending_deletes` lists those.
        """
        with self._session("list_unsent_slack_outbox") as session:
            query = select(SqlProjectSlackOutbox).where(
                SqlProjectSlackOutbox.workspace_id == current_workspace_id(),
                SqlProjectSlackOutbox.binding_id == binding_id,
                SqlProjectSlackOutbox.state.notin_(("posted", CANCELLED, *DELETE_STATES)),
            )
            if thread_ts is not None:
                query = query.where(SqlProjectSlackOutbox.thread_ts == thread_ts)
            rows = session.scalars(
                query.order_by(SqlProjectSlackOutbox.created_at.desc()).limit(limit)
            ).all()
            return [_outbox_item(row) for row in reversed(rows)]

    def claim_replies(
        self, binding_id: str, *, limit: int = 10, thread_ts: str | None = None
    ) -> list[RelayReply]:
        """Lease up to *limit* replies to post, oldest first.

        A reply whose earlier lease ran out, or whose post was uncertain, comes
        back with ``check_first`` so the watcher looks for it before reposting. With no
        *thread_ts*, the Lead's queued top-level posts are left for :meth:`claim_posts`.
        """
        now = now_epoch()

        def write(session: Session) -> list[RelayReply]:
            rows = session.scalars(
                select(SqlProjectSlackOutbox)
                .where(
                    SqlProjectSlackOutbox.workspace_id == current_workspace_id(),
                    SqlProjectSlackOutbox.binding_id == binding_id,
                    SqlProjectSlackOutbox.state.in_(("pending", "claimed", "uncertain")),
                    SqlProjectSlackOutbox.thread_ts == thread_ts
                    if thread_ts
                    else SqlProjectSlackOutbox.thread_ts != TOP_LEVEL_POST,
                )
                .order_by(SqlProjectSlackOutbox.created_at)
                .limit(max(limit * 3, limit))
            ).all()
            claimed: list[RelayReply] = []
            for row in rows:
                if len(claimed) >= limit:
                    break
                if row.state == "claimed" and (row.lease_until or 0) > now:
                    continue
                check_first = row.state in ("claimed", "uncertain")
                row.state = "claimed"
                row.attempts += 1
                row.lease_until = now + REPLY_LEASE_SECONDS
                row.updated_at = now
                claimed.append(
                    RelayReply(row.id, row.thread_ts, row.text, check_first, row.created_at)
                )
            return claimed

        return run_write_transaction(self._session_immediate, "claim_slack_replies", write)

    def ack_reply(
        self,
        binding_id: str,
        reply_id: str,
        *,
        slack_ts: str | None = None,
        failed: str | None = None,
        uncertain: bool = False,
    ) -> str:
        """Settle a claimed reply; returns its new state.

        A posted top-level Lead post becomes a tracked thread, so replies to it are relayed.
        """
        now = now_epoch()

        def write(session: Session) -> str:
            workspace = current_workspace_id()
            row = session.get(SqlProjectSlackOutbox, (workspace, reply_id))
            if row is None or row.binding_id != binding_id:
                raise OmnigentError("No such reply", code=ErrorCode.NOT_FOUND)
            if row.state == "posted" or row.state in DELETE_STATES:
                return row.state
            if row.state == CANCELLED and not slack_ts:
                # Withdrawn while the watcher held it; only a post that went out changes that.
                row.lease_until = None
                row.updated_at = now
                return row.state
            if slack_ts:
                row.state, row.slack_ts, row.last_error = "posted", slack_ts, None
                if row.thread_ts == TOP_LEVEL_POST and (
                    session.get(SqlProjectSlackThread, (workspace, binding_id, slack_ts)) is None
                ):
                    session.add(
                        SqlProjectSlackThread(
                            workspace_id=workspace,
                            binding_id=binding_id,
                            thread_ts=slack_ts,
                            root_user=LEAD_POST_AUTHOR,
                            request_ts=slack_ts,
                            last_seen_ts=slack_ts,
                            created_at=now,
                            updated_at=now,
                        )
                    )
            elif uncertain:
                row.state = "uncertain"
            else:
                row.last_error = (failed or "failed")[:500]
                row.state = "failed" if row.attempts >= REPLY_ATTEMPTS_MAX else "pending"
            row.lease_until = None
            row.updated_at = now
            return row.state

        return run_write_transaction(self._session_immediate, "ack_slack_reply", write)

    def cancel(self, binding_id: str, item_id: str) -> tuple[OutboxItem, bool]:
        """Withdraw a queued post or reply that hasn't gone out, so it's never leased again.

        :returns: The item, and whether this call cancelled it (``False`` if it already was).
        :raises OmnigentError: ``NOT_FOUND`` for another link's item; ``CONFLICT`` once it's
            posted, or while the watcher holds it, since it may be posting it right now.
        """
        now = now_epoch()

        def write(session: Session) -> tuple[OutboxItem, bool]:
            row = session.get(SqlProjectSlackOutbox, (current_workspace_id(), item_id))
            if row is None or row.binding_id != binding_id:
                raise OmnigentError("No such Slack post or reply", code=ErrorCode.NOT_FOUND)
            if row.state == "posted" or row.state in DELETE_STATES:
                raise OmnigentError(
                    "It's already posted in Slack, so it can't be cancelled",
                    code=ErrorCode.CONFLICT,
                )
            if row.state == "claimed" and (row.lease_until or 0) > now:
                raise OmnigentError(
                    "The channel watcher is posting it right now; check again in a few "
                    "minutes, and cancel it then if it didn't go out",
                    code=ErrorCode.CONFLICT,
                )
            changed = row.state != CANCELLED
            if changed:
                row.state = CANCELLED
                row.lease_until = None
                row.updated_at = now
            return _outbox_item(row), changed

        return run_write_transaction(self._session_immediate, "cancel_slack_outbox_item", write)

    def check_deletable(self, binding_id: str, item_id: str) -> OutboxItem:
        """The Lead's posted top-level post *item_id* of this link, if it may be deleted.

        One already queued for deletion, or deleted, is returned as it stands.

        :raises OmnigentError: ``NOT_FOUND`` for another link's item; ``FORBIDDEN`` for a
            thread reply; ``CONFLICT`` when it hasn't gone out or someone replied in its thread.
        """
        with self._session("check_slack_post_deletable") as session:
            return _outbox_item(_deletable_row(session, binding_id, item_id))

    def request_delete(self, binding_id: str, item_id: str) -> tuple[OutboxItem, bool]:
        """Queue the deletion of the Lead's posted top-level post, for the watcher.

        :returns: The item, and whether this call queued it (``False`` if it already was,
            or it's gone).
        :raises OmnigentError: as :meth:`check_deletable`.
        """
        now = now_epoch()

        def write(session: Session) -> tuple[OutboxItem, bool]:
            row = _deletable_row(session, binding_id, item_id)
            if row.state not in ("posted", DELETE_FAILED):
                return _outbox_item(row), False
            row.state = DELETE_PENDING
            row.attempts = 0
            row.last_error = None
            row.lease_until = None
            row.updated_at = now
            return _outbox_item(row), True

        return run_write_transaction(self._session_immediate, "request_slack_post_delete", write)

    def claim_deletes(self, binding_id: str, *, limit: int = 10) -> list[LeasedDelete]:
        """Lease up to *limit* queued deletions, oldest request first.

        One whose earlier lease ran out comes back with ``check_first``: it may be gone already.
        """
        now = now_epoch()

        def write(session: Session) -> list[LeasedDelete]:
            rows = session.scalars(
                select(SqlProjectSlackOutbox)
                .where(
                    SqlProjectSlackOutbox.workspace_id == current_workspace_id(),
                    SqlProjectSlackOutbox.binding_id == binding_id,
                    SqlProjectSlackOutbox.thread_ts == TOP_LEVEL_POST,
                    SqlProjectSlackOutbox.state.in_((DELETE_PENDING, DELETE_CLAIMED)),
                )
                .order_by(SqlProjectSlackOutbox.updated_at)
                .limit(max(limit * 3, limit))
            ).all()
            leased: list[LeasedDelete] = []
            for row in rows:
                if len(leased) >= limit:
                    break
                if not row.slack_ts or (
                    row.state == DELETE_CLAIMED and (row.lease_until or 0) > now
                ):
                    continue
                check_first = row.state == DELETE_CLAIMED
                row.state = DELETE_CLAIMED
                row.attempts += 1
                row.lease_until = now + REPLY_LEASE_SECONDS
                row.updated_at = now
                leased.append(LeasedDelete(row.id, row.slack_ts, check_first))
            return leased

        return run_write_transaction(self._session_immediate, "claim_slack_post_deletes", write)

    def ack_delete(
        self,
        binding_id: str,
        item_id: str,
        *,
        deleted: bool = False,
        failed: str | None = None,
        final: bool = False,
    ) -> OutboxItem:
        """Settle a leased deletion: gone, or failed (retried a few times unless *final*).

        A deleted post's tracked thread is dropped, so the watcher stops reading it.
        """
        now = now_epoch()

        def write(session: Session) -> OutboxItem:
            workspace = current_workspace_id()
            row = session.get(SqlProjectSlackOutbox, (workspace, item_id))
            if row is None or row.binding_id != binding_id or row.state not in DELETE_STATES:
                raise OmnigentError("No such Slack post delete", code=ErrorCode.NOT_FOUND)
            if row.state in (DELETED, DELETE_FAILED):
                return _outbox_item(row)
            if deleted:
                row.state, row.last_error = DELETED, None
                thread = (
                    session.get(SqlProjectSlackThread, (workspace, binding_id, row.slack_ts))
                    if row.slack_ts
                    else None
                )
                if thread is not None and thread.root_user == LEAD_POST_AUTHOR:
                    session.delete(thread)
            else:
                row.last_error = (failed or "failed")[:500]
                row.state = (
                    DELETE_FAILED
                    if final or row.attempts >= REPLY_ATTEMPTS_MAX
                    else DELETE_PENDING
                )
            row.lease_until = None
            row.updated_at = now
            return _outbox_item(row)

        return run_write_transaction(self._session_immediate, "ack_slack_post_delete", write)

    def pending_deletes(self, binding_id: str, *, limit: int = 20) -> list[OutboxItem]:
        """This link's queued or failed deletions, oldest request first."""
        with self._session("list_pending_slack_post_deletes") as session:
            rows = session.scalars(
                select(SqlProjectSlackOutbox)
                .where(
                    SqlProjectSlackOutbox.workspace_id == current_workspace_id(),
                    SqlProjectSlackOutbox.binding_id == binding_id,
                    SqlProjectSlackOutbox.state.in_(
                        (DELETE_PENDING, DELETE_CLAIMED, DELETE_FAILED)
                    ),
                )
                .order_by(SqlProjectSlackOutbox.updated_at)
                .limit(limit)
            ).all()
            return [_outbox_item(row) for row in rows]


def _deletable_row(session: Session, binding_id: str, item_id: str) -> SqlProjectSlackOutbox:
    """Check that the Lead may delete outbox item *item_id*; see ``check_deletable``."""
    workspace = current_workspace_id()
    row = session.get(SqlProjectSlackOutbox, (workspace, item_id))
    if row is None or row.binding_id != binding_id:
        raise OmnigentError("No such Slack post", code=ErrorCode.NOT_FOUND)
    if row.thread_ts != TOP_LEVEL_POST:
        raise OmnigentError(
            "Only the Lead's own top-level posts can be deleted, not replies in a thread",
            code=ErrorCode.FORBIDDEN,
        )
    if row.state in DELETE_STATES and row.state != DELETE_FAILED:
        return row
    if row.state not in ("posted", DELETE_FAILED) or not row.slack_ts:
        raise OmnigentError(
            "It hasn't gone out, so there's nothing to delete; cancel it with "
            "sys_slack_cancel instead",
            code=ErrorCode.CONFLICT,
        )
    thread = session.get(SqlProjectSlackThread, (workspace, binding_id, row.slack_ts))
    if thread is not None and thread.last_seen_ts != thread.thread_ts:
        raise OmnigentError(
            "Someone replied in its thread, so it's kept; only posts nobody answered can be "
            "deleted",
            code=ErrorCode.CONFLICT,
        )
    return row
