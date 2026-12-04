"""Durable waiters and the ledger of user actions on A2UI surfaces.

Rows of ``a2ui_waiters`` and ``a2ui_actions`` live beside ``a2ui_surfaces`` in
the database that holds the session's metadata, so accepting an action checks
the surface's committed revision in the same transaction that records it.

An action moves ``accepted`` -> ``claimed`` (as a tool result or a message,
until ``claim_expires_at``) -> ``delivered``, or ``undeliverable`` once its
session won't take it.
A waiter is registered in a render's staging transaction
(:meth:`A2uiActionStore.waiter_hook`), so it exists before any client sees the
surface; the first accepted action claims it. An undelivered claim past its
expiry is due for recovery (:meth:`A2uiActionStore.claim_due_actions`).

A message delivery holds a lease, a counter every change of claim bumps; a
deliverer completes or defers the action only while the row still carries the
lease it was given. A runner's acknowledgement delivers a tool result under the
collector's lease, so that runner's release can still take it back.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import and_, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    A2UI_ACTION_LABELS_MAX_STORED_BYTES,
    A2UI_ACTION_NAME_MAX_CHARS,
    A2UI_ACTION_PAYLOAD_MAX_STORED_BYTES,
    A2UI_COMPONENT_ID_MAX_CHARS,
    SqlA2uiAction,
    SqlA2uiSurface,
    SqlA2uiWaiter,
    current_workspace_id,
)
from omnigent.db.envelope import seal
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent_a2ui.actions import A2uiActionError, Submission, _json_equal
from omnigent_a2ui.protocol import LIMIT_EXCEEDED, A2uiValidationError
from omnigent_a2ui.service import WaiterHook
from omnigent_a2ui.stores.surface_store import _PRODUCER_CODES as _SURFACE_PRODUCER_CODES
from omnigent_a2ui.stores.surface_store import _STATUS_CODES as _SURFACE_STATUS_CODES

ActionStatus = Literal["accepted", "claimed", "delivered", "undeliverable"]
Delivery = Literal["tool_result", "message"]

# How long a tool-result claim made at accept time waits for the runner to collect it.
ACCEPT_CLAIM_TTL_S = 30
# How long a collected tool result has to reach the transcript before recovery.
COLLECTED_CLAIM_TTL_S = 60
# How long one message delivery in flight holds an action; outlasts the slowest
# dispatch, so a second deliverer never posts it alongside a slow first one.
MESSAGE_LEASE_S = 300
# When a failed post is tried again: doubling from this after each failure...
DELIVERY_RETRY_S = 30
# ...up to this, so a session that can't take messages isn't retried every few seconds.
MAX_DELIVERY_RETRY_S = 30 * 60
# An action still undelivered this long after it was accepted is dropped.
MAX_DELIVERY_AGE_S = 24 * 3600
# Open waiters a session may have; a wait=true render past them is refused, so the
# lookup an action makes, which reads this many, always sees every open waiter.
_MAX_OPEN_WAITERS = 50

_ACTION_STATUS: dict[str, int] = {"accepted": 1, "claimed": 2, "delivered": 3, "undeliverable": 4}
_ACTION_STATUS_NAMES = {code: name for name, code in _ACTION_STATUS.items()}
# Statuses no delivery leaves.
_FINAL_STATUSES = frozenset({_ACTION_STATUS["delivered"], _ACTION_STATUS["undeliverable"]})
_DELIVERY: dict[str, int] = {"tool_result": 1, "message": 2}
_DELIVERY_NAMES = {code: name for name, code in _DELIVERY.items()}
_WAITER_STATUS: dict[str, int] = {"open": 1, "claimed": 2, "closed": 3}
_SURFACE_LIVE = _SURFACE_STATUS_CODES["live"]
# Users act only on tool surfaces; MCP surfaces are display-only.
_SURFACE_INTERACTIVE_PRODUCER = _SURFACE_PRODUCER_CODES["tool"]


class IndexOutdatedError(Exception):
    """The surface committed a revision after the caller built its component index."""


@dataclass(frozen=True)
class ActionRow:
    """One action as the ledger holds it."""

    workspace_id: int
    session_id: str
    action_id: str
    instance_id: str
    revision: int
    component_id: str
    name: str
    context: dict[str, object]
    field_labels: dict[str, str]
    submitted_by: str | None
    status: ActionStatus
    delivery: Delivery
    may_duplicate: bool
    claim_expires_at: int | None
    # The fencing token of the current claim; see _claim.
    lease: int
    waiter_id: str | None
    action_cursor: int
    created_at: int
    delivered_at: int | None

    @property
    def receipt(self) -> dict[str, object]:
        """The accept's ``200`` body; an action that claimed a waiter went as a tool result."""
        return {
            "action_id": self.action_id,
            "status": "accepted",
            "delivery": "message" if self.waiter_id is None else "tool_result",
            "action_cursor": self.action_cursor,
        }

    def submission(self) -> Submission:
        return Submission(
            action_id=self.action_id,
            revision=self.revision,
            component_id=self.component_id,
            name=self.name,
            context=self.context,
        )


@dataclass(frozen=True)
class AcceptResult:
    """An accepted action; ``retried`` for an exact retry."""

    action: ActionRow
    retried: bool

    @property
    def receipt(self) -> dict[str, object]:
        """The ``200`` body, the same for every exact retry."""
        return self.action.receipt

    @property
    def action_cursor(self) -> int:
        """Actions accepted on the instance, this one included, when it was accepted."""
        return self.action.action_cursor


@dataclass(frozen=True)
class WaiterPoll:
    """A waiter's state: still ``open``, holding its claimed ``action``, or ``closed``."""

    status: Literal["open", "action", "closed"]
    action: ActionRow | None = None


def _action_row(sql: SqlA2uiAction) -> ActionRow:
    return ActionRow(
        workspace_id=sql.workspace_id,
        session_id=sql.conversation_id,
        action_id=sql.action_id,
        instance_id=sql.instance_id,
        revision=sql.revision,
        component_id=sql.component_id,
        name=sql.name,
        context=dict(sql.payload),
        field_labels=dict(sql.field_labels),
        submitted_by=sql.submitted_by,
        status=_ACTION_STATUS_NAMES[sql.status],  # type: ignore[arg-type]
        delivery=_DELIVERY_NAMES[sql.delivery],  # type: ignore[arg-type]
        may_duplicate=sql.may_duplicate,
        claim_expires_at=sql.claim_expires_at,
        lease=sql.lease,
        waiter_id=sql.waiter_id,
        action_cursor=sql.action_cursor,
        created_at=sql.created_at,
        delivered_at=sql.delivered_at,
    )


def _same_submission(
    row: SqlA2uiAction, instance_id: str, sub: Submission, submitted_by: str | None
) -> bool:
    """Whether a submission is an exact retry of the recorded action."""
    return (
        row.instance_id == instance_id
        and row.revision == sub.revision
        and row.component_id == sub.component_id
        and row.name == sub.name
        and row.submitted_by == submitted_by
        and _json_equal(row.payload, sub.context)
    )


def _fitting_labels(labels: Mapping[str, str]) -> dict[str, str]:
    """The labels, dropping the last ones until their envelope fits the column."""
    kept = dict(labels)
    while kept and len(seal(kept)) > A2UI_ACTION_LABELS_MAX_STORED_BYTES:
        kept.popitem()
    return kept


def _claim(action: SqlA2uiAction, expires_at: int | None) -> None:
    """Set the claim's expiry, ``None`` once nothing more is due, and take a new lease.

    The lease is the fencing token: every change of claim, a hand-off or a
    renewal, bumps it, so only the latest holder completes or defers the action,
    even when two claims share an expiry second.
    """
    action.claim_expires_at = expires_at
    action.lease += 1


def _to_message(action: SqlA2uiAction, now: int, *, may_duplicate: bool) -> None:
    """Hand an undelivered claim to message delivery, leased to the caller."""
    action.status = _ACTION_STATUS["claimed"]
    action.delivery = _DELIVERY["message"]
    action.may_duplicate = may_duplicate
    _claim(action, now + MESSAGE_LEASE_S)


class A2uiActionStore:
    """SQLAlchemy-backed waiters and action ledger for A2UI surfaces."""

    def __init__(self, db_uri: str) -> None:
        """Open the store.

        :param db_uri: SQLAlchemy URI of the database holding ``a2ui_surfaces``,
            e.g. ``"sqlite:///omnigent.db"``.
        """
        engine = get_or_create_engine(db_uri)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.a2ui_actions"
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.a2ui_actions", immediate=True
        )

    def waiter_hook(self, *, session_id: str, expires_in_s: float) -> WaiterHook:
        """A render hook that registers a waiter for the instances the render changes.

        The service calls it once, inside its staging transaction; a retried
        render reuses the waiter id it returned.
        """

        def register(session: Session, instance_ids: list[str]) -> str:
            now = now_epoch()
            # The render holds the session's head row, so this count is exact.
            if self._open_waiter_count(session, session_id, now) >= _MAX_OPEN_WAITERS:
                raise A2uiValidationError(
                    LIMIT_EXCEEDED,
                    f"a session can have at most {_MAX_OPEN_WAITERS} open waits;"
                    " render with wait=false, or retry once a wait ends",
                )
            waiter_id = uuid.uuid4().hex
            session.add(
                SqlA2uiWaiter(
                    workspace_id=current_workspace_id(),
                    conversation_id=session_id,
                    waiter_id=waiter_id,
                    instance_ids=list(instance_ids),
                    status=_WAITER_STATUS["open"],
                    action_id=None,
                    expires_at=now + math.ceil(expires_in_s),
                    created_at=now,
                )
            )
            return waiter_id

        return register

    def accept(
        self,
        session_id: str,
        instance_id: str,
        sub: Submission,
        submitted_by: str | None,
        *,
        index_revision: int,
        validate: Callable[[], None] | None = None,
        field_labels: Mapping[str, str] | None = None,
        session_closed: bool = False,
    ) -> AcceptResult:
        """Record an action in one transaction, in the spec's order of checks.

        An exact ``action_id`` retry returns the original receipt; the same id
        for a different action is 409 ``ACTION_ID_REUSED``. Otherwise a
        missing (404) or display-only (403) surface, a closed session or
        surface, or a stale revision (409) is
        rejected, then ``validate`` runs (422/413 from the caller), then a
        button already used at this revision is 409 ``CONSUMED``. The action is
        claimed as a tool result when an open waiter covers the instance, and
        otherwise leased for message delivery.

        :param index_revision: The revision of the component index the caller
            validates against; :class:`IndexOutdatedError` if it isn't current.
        :param field_labels: The producer's labels at that revision, kept so
            every redelivery frames the same text; trimmed to fit storage.
        :param session_closed: The session is closed, so it takes no new actions.
        :raises A2uiActionError: For each rejection above.
        """
        labels = _fitting_labels(field_labels or {})

        def write(session: Session) -> AcceptResult:
            checked = self._check(
                session,
                session_id,
                instance_id,
                sub,
                submitted_by,
                index_revision=index_revision,
                validate=validate,
                session_closed=session_closed,
                lock=True,
            )
            if isinstance(checked, AcceptResult):
                return checked
            cursor = checked
            now = now_epoch()
            waiter = self._open_waiter_for(session, session_id, instance_id, now)
            delivery = "message" if waiter is None else "tool_result"
            row = SqlA2uiAction(
                workspace_id=current_workspace_id(),
                conversation_id=session_id,
                action_id=sub.action_id,
                instance_id=instance_id,
                revision=sub.revision,
                component_id=sub.component_id,
                name=sub.name,
                payload=sub.context,
                field_labels=labels,
                submitted_by=submitted_by,
                status=_ACTION_STATUS["accepted" if waiter is None else "claimed"],
                delivery=_DELIVERY[delivery],
                may_duplicate=False,
                failed_deliveries=0,
                claim_expires_at=now + (MESSAGE_LEASE_S if waiter is None else ACCEPT_CLAIM_TTL_S),
                lease=1,
                waiter_id=None if waiter is None else waiter.waiter_id,
                action_cursor=cursor + 1,
                created_at=now,
                delivered_at=None,
            )
            session.add(row)
            if waiter is not None:
                waiter.status = _WAITER_STATUS["claimed"]
                waiter.action_id = sub.action_id
            session.flush()
            return AcceptResult(action=_action_row(row), retried=False)

        try:
            return run_write_transaction(self._session_immediate, "accept_action", write)
        except IntegrityError:
            # Accepts of one action_id on two surfaces lock different rows, so both can
            # miss each other's; the loser reads the winner's row the second time.
            return run_write_transaction(self._session_immediate, "accept_action", write)

    def check(
        self,
        session_id: str,
        instance_id: str,
        sub: Submission,
        submitted_by: str | None,
        *,
        index_revision: int,
        validate: Callable[[], None] | None = None,
        session_closed: bool = False,
    ) -> AcceptResult | None:
        """Run :meth:`accept`'s checks without recording the action.

        For work that must come between the checks and the record, such as the
        input policies; after it, only a concurrent change can refuse the accept.

        :returns: An exact retry's result, or ``None`` when :meth:`accept` would
            record the action.
        :raises A2uiActionError: As :meth:`accept` does.
        :raises IndexOutdatedError: As :meth:`accept` does.
        """
        with self._session("check_action") as session:
            checked = self._check(
                session,
                session_id,
                instance_id,
                sub,
                submitted_by,
                index_revision=index_revision,
                validate=validate,
                session_closed=session_closed,
                lock=False,
            )
            return checked if isinstance(checked, AcceptResult) else None

    def _check(
        self,
        session: Session,
        session_id: str,
        instance_id: str,
        sub: Submission,
        submitted_by: str | None,
        *,
        index_revision: int,
        validate: Callable[[], None] | None,
        session_closed: bool,
        lock: bool,
    ) -> AcceptResult | int:
        """:meth:`accept`'s checks, in order.

        :param lock: Lock the surface row, for an accept that records the action.
        :returns: An exact retry's result, or the instance's action cursor when
            the action may be recorded.
        """
        query = select(SqlA2uiSurface).where(
            SqlA2uiSurface.workspace_id == current_workspace_id(),
            SqlA2uiSurface.conversation_id == session_id,
            SqlA2uiSurface.instance_id == instance_id,
        )
        surface = session.scalars(query.with_for_update() if lock else query).one_or_none()
        existing = self._existing_action(session, session_id, sub.action_id)
        if existing is not None and _same_submission(existing, instance_id, sub, submitted_by):
            return AcceptResult(action=_action_row(existing), retried=True)
        if surface is None:
            raise A2uiActionError(404, "NOT_FOUND", f"no surface instance {instance_id}")
        if surface.producer_kind != _SURFACE_INTERACTIVE_PRODUCER:
            raise A2uiActionError(403, "NOT_INTERACTIVE", "this surface is display-only")
        cursor = self._cursor(session, session_id, instance_id)
        details: dict[str, object] = {
            "revision": surface.committed_revision,
            "action_cursor": cursor,
        }
        if existing is not None:
            raise A2uiActionError(
                409,
                "ACTION_ID_REUSED",
                "the action_id was already used for a different action",
                details=details,
            )
        if session_closed:
            raise A2uiActionError(409, "CLOSED", "the session is closed", details=details)
        if surface.status != _SURFACE_LIVE:
            raise A2uiActionError(409, "CLOSED", "the surface is closed", details=details)
        if sub.revision != surface.committed_revision:
            raise A2uiActionError(
                409, "STALE_REVISION", "the surface has changed", details=details
            )
        if index_revision != surface.committed_revision:
            raise IndexOutdatedError(instance_id)
        if validate is not None:
            validate()
        if len(sub.component_id) > A2UI_COMPONENT_ID_MAX_CHARS or (
            len(sub.name) > A2UI_ACTION_NAME_MAX_CHARS
        ):
            raise A2uiActionError(
                422, "UNDECLARED_ACTION", "the component id or action name is too long"
            )
        if len(seal(sub.context)) > A2UI_ACTION_PAYLOAD_MAX_STORED_BYTES:
            raise A2uiActionError(
                413, "PAYLOAD_TOO_LARGE", "the action context is too large to store"
            )
        used = session.scalars(
            select(SqlA2uiAction.action_id)
            .where(
                *self._instance_key(session_id, instance_id),
                SqlA2uiAction.revision == surface.committed_revision,
                SqlA2uiAction.component_id == sub.component_id,
            )
            .limit(1)
        ).first()
        if used is not None:
            raise A2uiActionError(409, "CONSUMED", "this button was already used", details=details)
        return cursor

    def get_action(self, session_id: str, action_id: str) -> ActionRow | None:
        """The action, or ``None``."""
        with self._session("read_action") as session:
            sql = session.scalars(
                select(SqlA2uiAction).where(*self._action_key(session_id, action_id))
            ).one_or_none()
            return None if sql is None else _action_row(sql)

    def waiter_status(
        self, session_id: str, waiter_id: str
    ) -> Literal["open", "claimed", "closed"]:
        """The waiter's status without changing it; an expired or unknown one is ``closed``."""
        with self._session("read_waiter") as session:
            waiter = session.scalars(
                select(SqlA2uiWaiter).where(
                    SqlA2uiWaiter.workspace_id == current_workspace_id(),
                    SqlA2uiWaiter.conversation_id == session_id,
                    SqlA2uiWaiter.waiter_id == waiter_id,
                )
            ).one_or_none()
            if waiter is None or waiter.status == _WAITER_STATUS["closed"]:
                return "closed"
            if waiter.status == _WAITER_STATUS["claimed"]:
                return "claimed"
            return "open" if waiter.expires_at > now_epoch() else "closed"

    def claim_for_waiter(self, session_id: str, waiter_id: str) -> WaiterPoll:
        """The waiter's state; a claimed action is returned with its claim refreshed.

        Repeated calls return the same action, so a lost response can be retried.
        """

        def write(session: Session) -> WaiterPoll:
            now = now_epoch()
            waiter = self._locked_waiter(session, session_id, waiter_id)
            if waiter is None or waiter.status == _WAITER_STATUS["closed"]:
                return WaiterPoll("closed")
            if waiter.status == _WAITER_STATUS["open"]:
                if waiter.expires_at <= now:
                    waiter.status = _WAITER_STATUS["closed"]
                    return WaiterPoll("closed")
                return WaiterPoll("open")
            action = self._collect(session, session_id, waiter, now)
            return WaiterPoll("closed") if action is None else WaiterPoll("action", action)

        return run_write_transaction(self._session_immediate, "claim_for_waiter", write)

    def close_waiter(
        self,
        session_id: str,
        waiter_id: str,
        *,
        keep_claim: bool = False,
        acknowledged_lease: int | None = None,
    ) -> ActionRow | None:
        """Close the waiter; an action that already claimed it is returned.

        An open waiter just closes (``None``). A claimed one whose tool result
        never went out is converted to message delivery and returned for
        redelivery; with ``keep_claim`` the tool-result claim is kept and
        refreshed instead, for a caller that still returns it as the tool result.

        :param acknowledged_lease: For a call that acknowledged the action but
            never returned it, the lease it acknowledged with: that delivery is
            taken back, and the action is redelivered as a message that may
            duplicate the tool result. Any later delivery has its own lease, so
            it stays.
        """

        def write(session: Session) -> ActionRow | None:
            now = now_epoch()
            waiter = self._locked_waiter(session, session_id, waiter_id)
            if waiter is None or waiter.status == _WAITER_STATUS["closed"]:
                return None
            if waiter.status == _WAITER_STATUS["open"]:
                waiter.status = _WAITER_STATUS["closed"]
                return None
            if keep_claim:
                return self._collect(session, session_id, waiter, now)
            action = self._locked_action(session, session_id, waiter.action_id)
            if action is None:
                return None
            taken_back = (
                acknowledged_lease is not None
                and action.status == _ACTION_STATUS["delivered"]
                and action.delivery == _DELIVERY["tool_result"]
                and action.lease == acknowledged_lease
            )
            if action.status in _FINAL_STATUSES and not taken_back:
                return None
            waiter.status = _WAITER_STATUS["closed"]
            action.delivered_at = None
            _to_message(action, now, may_duplicate=taken_back)
            return _action_row(action)

        return run_write_transaction(self._session_immediate, "close_waiter", write)

    def close_open_waiters(self, session_id: str) -> list[str]:
        """Close the session's open waiters, so later actions become messages.

        For a turn that stopped: a native harness doesn't cancel the tool call
        it left waiting, which would otherwise take an action the agent never
        sees. Claimed waiters are left to their delivery.

        :returns: The ids of the waiters it closed.
        """

        def write(session: Session) -> list[str]:
            waiters = session.scalars(
                select(SqlA2uiWaiter)
                .where(*self._open_waiters_key(session_id, now_epoch()))
                .order_by(SqlA2uiWaiter.created_at, SqlA2uiWaiter.waiter_id)
                .with_for_update()
            ).all()
            for waiter in waiters:
                waiter.status = _WAITER_STATUS["closed"]
            return [waiter.waiter_id for waiter in waiters]

        return run_write_transaction(self._session_immediate, "close_open_waiters", write)

    def withdraw_waiter(self, session_id: str, waiter_id: str) -> None:
        """Close the waiter and withdraw an undelivered action that claimed it.

        For a closed session, whose agent takes no more input: the action
        becomes undeliverable instead of reaching the agent as a tool result.
        """

        def write(session: Session) -> None:
            waiter = self._locked_waiter(session, session_id, waiter_id)
            if waiter is None or waiter.status == _WAITER_STATUS["closed"]:
                return
            claimed = waiter.status == _WAITER_STATUS["claimed"]
            waiter.status = _WAITER_STATUS["closed"]
            action = (
                self._locked_action(session, session_id, waiter.action_id) if claimed else None
            )
            if action is not None and action.status not in _FINAL_STATUSES:
                action.status = _ACTION_STATUS["undeliverable"]
                _claim(action, None)

        run_write_transaction(self._session_immediate, "withdraw_waiter", write)

    def redeliver_as_message(
        self, session_id: str, action_id: str, *, may_duplicate: bool, lease: int
    ) -> ActionRow | None:
        """Convert the caller's claim to message delivery, leased to the caller.

        Closes its waiter. ``None`` unless ``lease`` still holds the action, e.g.
        once a runner collected it after the caller leased it.

        :param lease: The ``lease`` of the caller's claim.
        """

        def write(session: Session) -> ActionRow | None:
            action = self._held_action_closing_waiter(session, session_id, action_id, lease)
            if action is None:
                return None
            _to_message(action, now_epoch(), may_duplicate=may_duplicate)
            return _action_row(action)

        return run_write_transaction(self._session_immediate, "redeliver_action", write)

    def defer_delivery(
        self, session_id: str, action_id: str, *, lease: int
    ) -> ActionStatus | None:
        """After a failed post, make the action due again; ``None`` unless ``lease`` holds it.

        The wait doubles with each of the action's failures, from
        :data:`DELIVERY_RETRY_S` up to :data:`MAX_DELIVERY_RETRY_S`.

        :param lease: The ``lease`` of the caller's claim.
        :returns: The action's status afterwards.
        """

        def write(session: Session) -> ActionStatus | None:
            action = self._held_action(session, session_id, action_id, lease)
            if action is None:
                return None
            action.failed_deliveries += 1
            exponent = min(action.failed_deliveries - 1, 16)
            delay = min(DELIVERY_RETRY_S * 2**exponent, MAX_DELIVERY_RETRY_S)
            _claim(action, now_epoch() + delay)
            return _ACTION_STATUS_NAMES[action.status]  # type: ignore[return-value]

        return run_write_transaction(self._session_immediate, "defer_action_delivery", write)

    def mark_delivered(
        self, session_id: str, action_id: str, delivery: Delivery, *, lease: int
    ) -> bool:
        """Record the action as delivered; ``False`` unless ``lease`` still holds it.

        :param lease: The ``lease`` of the caller's claim.
        """

        def write(session: Session) -> bool:
            action = self._held_action(session, session_id, action_id, lease)
            if action is None:
                return False
            action.status = _ACTION_STATUS["delivered"]
            action.delivery = _DELIVERY[delivery]
            _claim(action, None)
            action.delivered_at = now_epoch()
            return True

        return run_write_transaction(self._session_immediate, "mark_action_delivered", write)

    def acknowledge(self, session_id: str, waiter_id: str, *, lease: int) -> bool:
        """Record the waiter's action as delivered, once its runner returned it as the tool result.

        For harnesses whose transcript never records the tool output, which the
        recovery sweep would otherwise redeliver as a message. The delivery keeps
        ``lease``, so a release naming it can take the delivery back
        (:meth:`close_waiter`).

        :param lease: The ``lease`` the collecting ``/wait`` returned.
        :returns: ``False`` unless ``lease`` still holds a tool-result claim on the waiter.
        """

        def write(session: Session) -> bool:
            # Lock the waiter before the action, the order close_waiter takes.
            waiter = self._locked_waiter(session, session_id, waiter_id)
            if waiter is None or waiter.action_id is None:
                return False
            action = self._held_action(session, session_id, waiter.action_id, lease)
            if action is None or action.delivery != _DELIVERY["tool_result"]:
                return False
            action.status = _ACTION_STATUS["delivered"]
            action.claim_expires_at = None
            action.delivered_at = now_epoch()
            return True

        return run_write_transaction(self._session_immediate, "acknowledge_tool_result", write)

    def give_up(self, session_id: str, action_id: str, *, lease: int) -> bool:
        """Mark the action undeliverable and close its waiter; ``False`` unless ``lease`` holds it.

        For an action its session can't take, e.g. one it refused or one that
        raced the session's close.

        :param lease: The ``lease`` of the caller's claim.
        """

        def write(session: Session) -> bool:
            action = self._held_action_closing_waiter(session, session_id, action_id, lease)
            if action is None:
                return False
            action.status = _ACTION_STATUS["undeliverable"]
            _claim(action, None)
            return True

        return run_write_transaction(self._session_immediate, "give_up_action", write)

    def discard(self, session_id: str, action_id: str) -> None:
        """Delete the action, e.g. once its session is gone."""

        def write(session: Session) -> None:
            session.execute(delete(SqlA2uiAction).where(*self._action_key(session_id, action_id)))

        run_write_transaction(self._session_immediate, "discard_action", write)

    def claim_due_actions(self, now: int, limit: int = 100) -> list[ActionRow]:
        """Undelivered actions whose claim expired by ``now``, across sessions.

        Each returned action is leased for :data:`MESSAGE_LEASE_S` from the
        clock at the claim, so another sweep doesn't take it at the same time;
        the returned row carries the lease. Rows carry their workspace.
        """

        def write(session: Session) -> list[ActionRow]:
            rows = session.scalars(
                select(SqlA2uiAction)
                .where(
                    SqlA2uiAction.claim_expires_at.is_not(None),
                    SqlA2uiAction.claim_expires_at <= now,
                )
                .order_by(
                    SqlA2uiAction.claim_expires_at,
                    SqlA2uiAction.workspace_id,
                    SqlA2uiAction.conversation_id,
                    SqlA2uiAction.action_id,
                )
                .limit(limit)
                .with_for_update()
            ).all()
            expires_at = now_epoch() + MESSAGE_LEASE_S
            for row in rows:
                _claim(row, expires_at)
            return [_action_row(row) for row in rows]

        return run_write_transaction(self._session_immediate, "claim_due_actions", write)

    def close_expired_waiters(self, now: int, limit: int = 100) -> int:
        """Close open waiters whose ``expires_at`` passed, across sessions; returns how many."""

        def write(session: Session) -> int:
            waiters = session.scalars(
                select(SqlA2uiWaiter)
                .where(
                    SqlA2uiWaiter.status == _WAITER_STATUS["open"],
                    SqlA2uiWaiter.expires_at <= now,
                )
                .order_by(
                    SqlA2uiWaiter.expires_at,
                    SqlA2uiWaiter.workspace_id,
                    SqlA2uiWaiter.conversation_id,
                    SqlA2uiWaiter.waiter_id,
                )
                .limit(limit)
                .with_for_update()
            ).all()
            for waiter in waiters:
                waiter.status = _WAITER_STATUS["closed"]
            return len(waiters)

        return run_write_transaction(self._session_immediate, "close_expired_waiters", write)

    def action_states(
        self, session_id: str, revisions: Mapping[str, int]
    ) -> dict[str, tuple[int, list[str]]]:
        """Per instance: ``(action_cursor, consumed_component_ids)`` at its revision.

        :param revisions: Each instance's committed revision, e.g. ``{"9f1c…": 3}``.
        """
        states: dict[str, tuple[int, list[str]]] = {
            instance_id: (0, []) for instance_id in revisions
        }
        if not revisions:
            return states
        with self._session("action_states") as session:
            rows = session.execute(
                select(
                    SqlA2uiAction.instance_id,
                    SqlA2uiAction.revision,
                    SqlA2uiAction.component_id,
                ).where(
                    SqlA2uiAction.workspace_id == current_workspace_id(),
                    SqlA2uiAction.conversation_id == session_id,
                    SqlA2uiAction.instance_id.in_(list(revisions)),
                )
            ).all()
        counts: dict[str, int] = dict.fromkeys(revisions, 0)
        consumed: dict[str, set[str]] = {instance_id: set() for instance_id in revisions}
        for instance_id, revision, component_id in rows:
            counts[instance_id] += 1
            if revision == revisions[instance_id]:
                consumed[instance_id].add(component_id)
        return {
            instance_id: (counts[instance_id], sorted(consumed[instance_id]))
            for instance_id in revisions
        }

    def open_waiter_instance_ids(self, session_id: str) -> set[str]:
        """Instances an open, unexpired waiter covers."""
        now = now_epoch()
        with self._session("open_waiter_instances") as session:
            waiters = session.scalars(
                select(SqlA2uiWaiter)
                .where(*self._open_waiters_key(session_id, now))
                .order_by(SqlA2uiWaiter.created_at, SqlA2uiWaiter.waiter_id)
                .limit(_MAX_OPEN_WAITERS)
            ).all()
            return {instance_id for waiter in waiters for instance_id in waiter.instance_ids}

    def _open_waiter_count(self, session: Session, session_id: str, now: int) -> int:
        """The session's open, unexpired waiters, counted up to the cap."""
        return len(
            session.scalars(
                select(SqlA2uiWaiter.waiter_id)
                .where(*self._open_waiters_key(session_id, now))
                .limit(_MAX_OPEN_WAITERS)
            ).all()
        )

    def _open_waiter_for(
        self, session: Session, session_id: str, instance_id: str, now: int
    ) -> SqlA2uiWaiter | None:
        """The oldest open, unexpired waiter covering the instance."""
        waiters = session.scalars(
            select(SqlA2uiWaiter)
            .where(*self._open_waiters_key(session_id, now))
            .order_by(SqlA2uiWaiter.created_at, SqlA2uiWaiter.waiter_id)
            .limit(_MAX_OPEN_WAITERS)
            .with_for_update()
        ).all()
        return next((waiter for waiter in waiters if instance_id in waiter.instance_ids), None)

    @staticmethod
    def _open_waiters_key(session_id: str, now: int) -> tuple[Any, ...]:
        """A session's open waiters that haven't expired; the sweep closes the rest."""
        return (
            SqlA2uiWaiter.workspace_id == current_workspace_id(),
            SqlA2uiWaiter.conversation_id == session_id,
            SqlA2uiWaiter.status == _WAITER_STATUS["open"],
            SqlA2uiWaiter.expires_at > now,
        )

    @staticmethod
    def _instance_key(session_id: str, instance_id: str) -> tuple[Any, ...]:
        return (
            SqlA2uiAction.workspace_id == current_workspace_id(),
            SqlA2uiAction.conversation_id == session_id,
            SqlA2uiAction.instance_id == instance_id,
        )

    @staticmethod
    def _action_key(session_id: str, action_id: str) -> tuple[Any, ...]:
        return (
            SqlA2uiAction.workspace_id == current_workspace_id(),
            SqlA2uiAction.conversation_id == session_id,
            SqlA2uiAction.action_id == action_id,
        )

    def _cursor(self, session: Session, session_id: str, instance_id: str) -> int:
        return (
            session.scalar(
                select(func.count())
                .select_from(SqlA2uiAction)
                .where(*self._instance_key(session_id, instance_id))
            )
            or 0
        )

    @staticmethod
    def _locked_waiter(session: Session, session_id: str, waiter_id: str) -> SqlA2uiWaiter | None:
        return session.scalars(
            select(SqlA2uiWaiter)
            .where(
                and_(
                    SqlA2uiWaiter.workspace_id == current_workspace_id(),
                    SqlA2uiWaiter.conversation_id == session_id,
                    SqlA2uiWaiter.waiter_id == waiter_id,
                )
            )
            .with_for_update()
        ).one_or_none()

    def _locked_action(
        self, session: Session, session_id: str, action_id: str | None
    ) -> SqlA2uiAction | None:
        if action_id is None:
            return None
        return session.scalars(
            select(SqlA2uiAction).where(*self._action_key(session_id, action_id)).with_for_update()
        ).one_or_none()

    def _collect(
        self, session: Session, session_id: str, waiter: SqlA2uiWaiter, now: int
    ) -> ActionRow | None:
        """The tool-result action that claimed ``waiter``, its claim refreshed for the collector.

        The same action comes back on every call, so a lost response can be retried.
        """
        action = self._locked_action(session, session_id, waiter.action_id)
        if action is None or action.delivery != _DELIVERY["tool_result"]:
            return None
        if action.status == _ACTION_STATUS["claimed"]:
            _claim(action, now + COLLECTED_CLAIM_TTL_S)
        return _action_row(action)

    @staticmethod
    def _existing_action(
        session: Session, session_id: str, action_id: str
    ) -> SqlA2uiAction | None:
        return session.get(SqlA2uiAction, (current_workspace_id(), session_id, action_id))

    def _held_action_closing_waiter(
        self, session: Session, session_id: str, action_id: str, lease: int
    ) -> SqlA2uiAction | None:
        """The action ``lease`` holds, locked, with its waiter closed; ``None`` otherwise."""
        waiter_id = session.scalars(
            select(SqlA2uiAction.waiter_id).where(*self._action_key(session_id, action_id))
        ).first()
        # Lock the waiter before the action, the order close_waiter takes.
        waiter = None if waiter_id is None else self._locked_waiter(session, session_id, waiter_id)
        action = self._held_action(session, session_id, action_id, lease)
        if action is not None and waiter is not None:
            waiter.status = _WAITER_STATUS["closed"]
        return action

    def _held_action(
        self, session: Session, session_id: str, action_id: str, lease: int
    ) -> SqlA2uiAction | None:
        """The undelivered action, locked, if the caller's ``lease`` is still its latest."""
        action = self._locked_action(session, session_id, action_id)
        if action is None or action.status in _FINAL_STATUSES or action.lease != lease:
            return None
        return action
