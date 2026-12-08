"""Storage for project Slack channel links and their audit trail.

A link (binding) ties one Slack channel, by its ``channel_id``, to one project;
Slack channel IDs are unique across workspaces. Both ends are unique in the
database, so two claims racing for the same channel or project can't both win.
Callers check who may change a link; this store only arbitrates and records.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlProjectSlackAudit,
    SqlProjectSlackBinding,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError

BINDING_STATES = ("claimed", "active", "disabled", "error", "needs_reconnect")
_AUDIT_PAGE_MAX = 100
# Recorded just before a watcher create is sent, so a lost answer is looked for, not repeated.
WATCHER_CREATE_SENT = "watcher_create_sent"
_BOT_USER_ID_KEY = "_bot_user_id"
# A fingerprint of the watcher's fields as last saved on the automation service.
WATCHER_VERSION_KEY = "_watcher_version"
# When the watcher last called the relay, and the owner's open card about it going quiet.
WATCHER_SEEN_KEY = "_watcher_seen_at"
WATCHER_QUIET_CARD_KEY = "_watcher_quiet_card"
# A watcher's calls are recorded at most this often, so each run writes once.
WATCHER_SEEN_WRITE_EVERY_S = 60
# Keys only the server writes; a person's saved destination never sets them.
_SERVER_DESTINATION_KEYS = frozenset(
    {_BOT_USER_ID_KEY, WATCHER_VERSION_KEY, WATCHER_SEEN_KEY, WATCHER_QUIET_CARD_KEY}
)
# Slack workspace and user IDs, e.g. T0123ABC and U0456DEF.
TEAM_ID = re.compile(r"^[TE][A-Z0-9]{2,30}$")
USER_ID = re.compile(r"^[UW][A-Z0-9]{2,30}$")


@dataclass(frozen=True)
class SlackBinding:
    """A project's Slack channel link as stored."""

    id: str
    project_id: str
    slack_team_id: str | None
    channel_id: str
    channel_name: str | None
    state: str
    destination: dict[str, Any] = field(default_factory=dict)
    automation_id: str | None = None
    last_error: str | None = None
    owner_user_id: str = ""
    created_by_user_id: str = ""
    updated_by_user_id: str = ""
    created_at: int = 0
    updated_at: int = 0

    @property
    def bot_user_id(self) -> str | None:
        """The Slack directory identity pinned by this binding's watcher."""
        return self.destination.get(_BOT_USER_ID_KEY)


@dataclass(frozen=True)
class SlackAuditEntry:
    id: str
    project_id: str
    binding_id: str | None
    actor_user_id: str | None
    action: str
    detail: dict[str, Any]
    created_at: int


class ChannelTakenError(OmnigentError):
    """The channel is already linked to another project."""

    def __init__(self, project_id: str) -> None:
        super().__init__(
            "That Slack channel is already linked to another project", code=ErrorCode.CONFLICT
        )
        self.project_id = project_id


def _binding(row: SqlProjectSlackBinding) -> SlackBinding:
    return SlackBinding(
        id=row.id,
        project_id=row.project_id,
        slack_team_id=row.slack_team_id,
        channel_id=row.channel_id,
        channel_name=row.channel_name,
        state=row.state,
        destination=dict(row.destination or {}),
        automation_id=row.automation_id,
        last_error=row.last_error,
        owner_user_id=row.owner_user_id,
        created_by_user_id=row.created_by_user_id,
        updated_by_user_id=row.updated_by_user_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _audit(row: SqlProjectSlackAudit) -> SlackAuditEntry:
    return SlackAuditEntry(
        id=row.id,
        project_id=row.project_id,
        binding_id=row.binding_id,
        actor_user_id=row.actor_user_id,
        action=row.action,
        detail=dict(row.detail or {}),
        created_at=row.created_at,
    )


class ProjectSlackStore:
    """Claims, updates and releases project Slack links, and keeps their audit log."""

    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.project_slack_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.project_slack_store", immediate=True
        )

    @staticmethod
    def _row_for_project(
        session: Session, project_id: str, *, lock: bool = False
    ) -> SqlProjectSlackBinding | None:
        query = select(SqlProjectSlackBinding).where(
            SqlProjectSlackBinding.workspace_id == current_workspace_id(),
            SqlProjectSlackBinding.project_id == project_id,
        )
        return session.scalar(query.with_for_update() if lock else query)

    @staticmethod
    def _record(
        session: Session,
        project_id: str,
        binding_id: str | None,
        actor_user_id: str | None,
        action: str,
        detail: dict[str, Any] | None,
        now: int,
    ) -> None:
        session.add(
            SqlProjectSlackAudit(
                workspace_id=current_workspace_id(),
                id=uuid.uuid4().hex,
                project_id=project_id,
                binding_id=binding_id,
                actor_user_id=actor_user_id,
                action=action,
                detail=detail or {},
                created_at=now,
            )
        )

    def get(self, project_id: str) -> SlackBinding | None:
        """The project's link, or ``None`` when it has none."""
        with self._session("get_project_slack_binding") as session:
            row = self._row_for_project(session, project_id)
            return None if row is None else _binding(row)

    def get_by_id(self, binding_id: str) -> SlackBinding | None:
        with self._session("get_slack_binding_by_id") as session:
            row = session.get(SqlProjectSlackBinding, (current_workspace_id(), binding_id))
            return None if row is None else _binding(row)

    def holder_of(self, channel_id: str) -> str | None:
        """The project that holds a channel, if any."""
        with self._session("find_slack_channel_holder") as session:
            return session.scalar(
                select(SqlProjectSlackBinding.project_id).where(
                    SqlProjectSlackBinding.workspace_id == current_workspace_id(),
                    SqlProjectSlackBinding.channel_id == channel_id,
                )
            )

    def claim(
        self,
        project_id: str,
        *,
        slack_team_id: str | None,
        channel_id: str,
        channel_name: str | None,
        destination: dict[str, Any],
        owner_user_id: str,
        actor_user_id: str,
    ) -> SlackBinding:
        """Link the project to a channel, or change which channel it is linked to.

        A new link starts ``claimed``; changing the channel of an existing link
        resets it to ``claimed`` so the watcher is reprovisioned for the new one.

        :raises ChannelTakenError: another project already holds the channel.
        """
        now = now_epoch()

        def write(session: Session) -> SlackBinding:
            row = self._row_for_project(session, project_id, lock=True)
            saved_destination = {
                key: value
                for key, value in destination.items()
                if key not in _SERVER_DESTINATION_KEYS
            }
            if row is None:
                row = SqlProjectSlackBinding(
                    workspace_id=current_workspace_id(),
                    id=uuid.uuid4().hex,
                    project_id=project_id,
                    slack_team_id=slack_team_id,
                    channel_id=channel_id,
                    channel_name=channel_name,
                    state="claimed",
                    destination=saved_destination,
                    owner_user_id=owner_user_id,
                    created_by_user_id=actor_user_id,
                    updated_by_user_id=actor_user_id,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                action = "linked"
            else:
                moved = row.channel_id != channel_id
                same_team = slack_team_id is None or slack_team_id == row.slack_team_id
                previous = row.destination or {}
                previous_bot = previous.get(_BOT_USER_ID_KEY)
                if not moved and same_team and previous_bot:
                    saved_destination[_BOT_USER_ID_KEY] = previous_bot
                if not moved:
                    # The same watcher keeps its last call and any open card about it.
                    for key in (WATCHER_SEEN_KEY, WATCHER_QUIET_CARD_KEY):
                        if key in previous:
                            saved_destination[key] = previous[key]
                if moved or slack_team_id is not None:
                    row.slack_team_id = slack_team_id
                row.channel_id = channel_id
                row.channel_name = channel_name
                row.destination = saved_destination
                row.updated_by_user_id = actor_user_id
                row.updated_at = now
                if moved:
                    row.state = "claimed"
                    row.last_error = None
                action = "relinked" if moved else "updated"
            session.flush()
            self._record(
                session,
                project_id,
                row.id,
                actor_user_id,
                action,
                {"slack_team_id": slack_team_id, "channel_id": channel_id},
                now,
            )
            return _binding(row)

        try:
            return run_write_transaction(self._session_immediate, "claim_slack_channel", write)
        except IntegrityError as exc:
            holder = self.holder_of(channel_id)
            if holder is not None and holder != project_id:
                raise ChannelTakenError(holder) from exc
            raise OmnigentError(
                "Another change to this project's Slack link landed at the same time; retry.",
                code=ErrorCode.CONFLICT,
            ) from exc

    def learn_team_id(self, binding_id: str, slack_team_id: str) -> None:
        """Record the Slack workspace a link's channel is in, once the watcher reports it."""

        def write(session: Session) -> None:
            row = session.get(SqlProjectSlackBinding, (current_workspace_id(), binding_id))
            if row is not None and row.slack_team_id is None:
                row.slack_team_id = slack_team_id

        run_write_transaction(self._session_immediate, "learn_slack_team_id", write)

    def pin_bot_identity(
        self,
        binding_id: str,
        *,
        channel_id: str,
        slack_team_id: str,
        bot_user_id: str,
    ) -> SlackBinding:
        """Pin the owner's watcher's directory lookup; reject identity changes.

        Callers authenticate the link's owner first.
        """

        def write(session: Session) -> SlackBinding:
            row = session.get(
                SqlProjectSlackBinding, (current_workspace_id(), binding_id), with_for_update=True
            )
            if row is None or row.state != "active" or row.channel_id != channel_id:
                raise OmnigentError(
                    "Slack link changed; reload its state", code=ErrorCode.FORBIDDEN
                )
            self._pin(session, row, slack_team_id=slack_team_id, bot_user_id=bot_user_id)
            return _binding(row)

        return run_write_transaction(self._session_immediate, "pin_slack_bot_identity", write)

    @classmethod
    def _pin(
        cls, session: Session, row: SqlProjectSlackBinding, *, slack_team_id: str, bot_user_id: str
    ) -> None:
        """Pin a verified bot on *row*, refusing to change an identity already pinned.

        :raises OmnigentError: ``CONFLICT`` when the team or the pinned bot differs.
        """
        previous = (row.destination or {}).get(_BOT_USER_ID_KEY)
        if (row.slack_team_id and row.slack_team_id != slack_team_id) or (
            previous and previous != bot_user_id
        ):
            raise OmnigentError(
                "Slack bot identity differs from this link; unlink and verify it again",
                code=ErrorCode.CONFLICT,
            )
        if previous == bot_user_id:
            return
        row.slack_team_id = slack_team_id
        row.destination = {**(row.destination or {}), _BOT_USER_ID_KEY: bot_user_id}
        cls._record(
            session,
            row.project_id,
            row.id,
            row.owner_user_id,
            "bot_identity_pinned",
            {"slack_team_id": slack_team_id, "bot_user_id": bot_user_id},
            now_epoch(),
        )

    def set_state(
        self,
        project_id: str,
        state: str,
        *,
        actor_user_id: str | None,
        last_error: str | None = None,
        automation_id: str | None = None,
        action: str | None = None,
        bot_identity: tuple[str, str] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> SlackBinding:
        """Move the link to *state*, recording why.

        :param detail: More to record with the audit entry, e.g. the setup step that failed.
        :param bot_identity: ``(slack_team_id, bot_user_id)`` to pin in the same transaction,
            so an activated link never serves without it.
        :raises OmnigentError: ``NOT_FOUND`` when the project has no link; ``CONFLICT`` when
            *bot_identity* differs from the pinned one, in which case nothing changes.
        """
        if state not in BINDING_STATES:
            raise ValueError(f"unknown Slack binding state {state!r}")
        now = now_epoch()

        def write(session: Session) -> SlackBinding:
            row = self._row_for_project(session, project_id)
            if row is None:
                raise OmnigentError("This project has no Slack link", code=ErrorCode.NOT_FOUND)
            row.state = state
            row.last_error = last_error
            if automation_id is not None:
                row.automation_id = automation_id
            if actor_user_id is not None:
                row.updated_by_user_id = actor_user_id
            row.updated_at = now
            self._record(
                session,
                project_id,
                row.id,
                actor_user_id,
                action or state,
                {**({"error": last_error} if last_error else {}), **(detail or {})} or None,
                now,
            )
            if bot_identity is not None:
                team_id, bot_user_id = bot_identity
                self._pin(session, row, slack_team_id=team_id, bot_user_id=bot_user_id)
            return _binding(row)

        return run_write_transaction(self._session_immediate, "set_slack_binding_state", write)

    def set_watcher_version(
        self, project_id: str, binding_id: str, version: str, *, action: str | None = None
    ) -> SlackBinding | None:
        """Record the fields the watcher was last saved with; ``None`` if the link changed.

        :param action: An audit entry to record with it, e.g. ``"watcher_refreshed"``.
        """
        now = now_epoch()

        def write(session: Session) -> SlackBinding | None:
            row = self._row_for_project(session, project_id, lock=True)
            if row is None or row.id != binding_id:
                return None
            row.destination = {**(row.destination or {}), WATCHER_VERSION_KEY: version}
            if action is not None:
                self._record(session, project_id, row.id, None, action, {"version": version}, now)
            return _binding(row)

        return run_write_transaction(self._session_immediate, "set_slack_watcher_version", write)

    def note_watcher_call(self, binding: SlackBinding, now: int) -> str | None:
        """Record that the link's watcher called the relay at *now*.

        Writes only when the last record is older than ``WATCHER_SEEN_WRITE_EVERY_S`` or a
        quiet card is open, which this call clears.

        :returns: The owner's quiet-watcher card this call cleared, if one was open.
        """
        seen = binding.destination.get(WATCHER_SEEN_KEY)
        recent = isinstance(seen, int) and now - seen < WATCHER_SEEN_WRITE_EVERY_S
        if recent and WATCHER_QUIET_CARD_KEY not in binding.destination:
            return None

        def write(session: Session) -> str | None:
            row = session.get(
                SqlProjectSlackBinding, (current_workspace_id(), binding.id), with_for_update=True
            )
            if row is None:
                return None
            destination = dict(row.destination or {})
            card = destination.pop(WATCHER_QUIET_CARD_KEY, None)
            destination[WATCHER_SEEN_KEY] = now
            row.destination = destination
            return card if isinstance(card, str) else None

        return run_write_transaction(self._session_immediate, "note_slack_watcher_call", write)

    def set_watcher_quiet_card(
        self, binding_id: str, card_id: str, *, seen_at: int | None
    ) -> bool:
        """Record the owner's card about a quiet watcher, unless the watcher called since.

        :param seen_at: The last call the card was about; a newer one means it's back.
        :returns: Whether the card was recorded.
        """

        def write(session: Session) -> bool:
            row = session.get(
                SqlProjectSlackBinding, (current_workspace_id(), binding_id), with_for_update=True
            )
            if row is None or (row.destination or {}).get(WATCHER_SEEN_KEY) != seen_at:
                return False
            row.destination = {**(row.destination or {}), WATCHER_QUIET_CARD_KEY: card_id}
            return True

        return run_write_transaction(self._session_immediate, "set_slack_watcher_card", write)

    def active(self, *, limit: int = 500) -> list[SlackBinding]:
        """Every active link, oldest first, for the quiet-watcher check."""
        with self._session("list_active_slack_bindings") as session:
            rows = session.scalars(
                select(SqlProjectSlackBinding)
                .where(
                    SqlProjectSlackBinding.workspace_id == current_workspace_id(),
                    SqlProjectSlackBinding.state == "active",
                )
                .order_by(SqlProjectSlackBinding.created_at)
                .limit(limit)
            ).all()
            return [_binding(row) for row in rows]

    def release(self, project_id: str, *, actor_user_id: str) -> SlackBinding | None:
        """Unlink: delete the project's link so its channel is free. ``None`` if none."""
        now = now_epoch()

        def write(session: Session) -> SlackBinding | None:
            row = self._row_for_project(session, project_id)
            if row is None:
                return None
            released = _binding(row)
            session.execute(
                delete(SqlProjectSlackBinding).where(
                    SqlProjectSlackBinding.workspace_id == current_workspace_id(),
                    SqlProjectSlackBinding.id == row.id,
                )
            )
            self._record(
                session,
                project_id,
                released.id,
                actor_user_id,
                "unlinked",
                {"slack_team_id": released.slack_team_id, "channel_id": released.channel_id},
                now,
            )
            return released

        return run_write_transaction(self._session_immediate, "release_slack_channel", write)

    def record(
        self,
        project_id: str,
        action: str,
        *,
        binding_id: str | None = None,
        actor_user_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append one audit entry, e.g. a relay delivery or a refused event."""
        now = now_epoch()

        def write(session: Session) -> None:
            self._record(session, project_id, binding_id, actor_user_id, action, detail, now)

        run_write_transaction(self._session, "record_slack_audit", write)

    def watcher_may_exist(self, project_id: str, binding_id: str) -> bool:
        """Whether setup may have made a watcher for *binding_id* without saving its ID.

        True once a create was sent, or when a setup failed before failures named their
        step, since that older setup saved the ID only once everything had worked.
        """
        audit = SqlProjectSlackAudit
        this_link = (
            audit.workspace_id == current_workspace_id(),
            audit.project_id == project_id,
            audit.binding_id == binding_id,
        )
        with self._session("check_slack_watcher_created") as session:
            sent = session.scalar(
                select(
                    select(audit.id)
                    .where(*this_link, audit.action == WATCHER_CREATE_SENT)
                    .exists()
                )
            )
            if sent:
                return True
            # Failures without a step all predate the marker, so they're the oldest.
            failures = session.scalars(
                select(audit.detail)
                .where(*this_link, audit.action == "provision_error")
                .order_by(audit.created_at)
                .limit(_AUDIT_PAGE_MAX)
            ).all()
        return any(not (detail or {}).get("step") for detail in failures)

    def audit(self, project_id: str, *, limit: int = 50) -> list[SlackAuditEntry]:
        """The project's audit entries, newest first."""
        with self._session("list_project_slack_audit") as session:
            rows = session.scalars(
                select(SqlProjectSlackAudit)
                .where(
                    SqlProjectSlackAudit.workspace_id == current_workspace_id(),
                    SqlProjectSlackAudit.project_id == project_id,
                )
                .order_by(SqlProjectSlackAudit.created_at.desc())
                .limit(max(1, min(limit, _AUDIT_PAGE_MAX)))
            ).all()
            return [_audit(row) for row in rows]
