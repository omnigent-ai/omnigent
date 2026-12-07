"""Each person's Otto binding: the ``assistant_profiles`` row and its session.

The row is the serialization point for provisioning. :meth:`AssistantProfileStore.claim`
inserts it, so of two concurrent first opens only one gets the claim and creates the
session. Its ``session_id`` stays NULL until :meth:`AssistantProfileStore.bind`, and the
claim's lease (``updated_at``) lets a later open take over when the claimant died.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import CursorResult, and_, or_, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.compression import encode
from omnigent.db.db_models import (
    ASSISTANT_SETTINGS_MAX_STORED_BYTES,
    SqlAssistantProfile,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError

# A claim whose session is still missing after this long may be taken over.
PROVISIONING_LEASE_S = 120


@dataclass(frozen=True)
class AssistantProfile:
    """One person's Otto binding.

    :param owner_user_id: The person, e.g. ``"alice@example.com"``.
    :param session_id: The current Otto session, or ``None`` while it is provisioned.
    :param enabled: Whether Otto is on for the person.
    :param last_seen_position: Exclusive transcript position the person has seen up to.
    :param created_at: Unix epoch seconds of the first open; never changes afterwards.
    :param updated_at: Unix epoch seconds of the last change.
    """

    owner_user_id: str
    session_id: str | None
    enabled: bool
    last_seen_position: int
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class AssistantClaim:
    """The outcome of :meth:`AssistantProfileStore.claim`.

    :param session_id: The bound session, when one exists.
    :param claimed: ``True`` when this caller must create the session and bind it.
    """

    session_id: str | None
    claimed: bool


def _to_profile(row: SqlAssistantProfile) -> AssistantProfile:
    return AssistantProfile(
        owner_user_id=row.owner_user_id,
        session_id=row.session_id,
        enabled=row.enabled,
        last_seen_position=row.last_seen_position,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _decode_settings(stored: str | None) -> dict[str, Any]:
    """The stored settings document, or ``{}`` when none is stored or it isn't an object."""
    if not stored:
        return {}
    try:
        document = json.loads(stored)
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


def _insert_if_missing(session: Session, values: dict[str, object]) -> bool:
    """Insert the profile unless one exists; ``True`` when this call inserted it."""
    dialect = session.get_bind().dialect.name
    if dialect == "mysql":
        stmt = mysql_insert(SqlAssistantProfile).values(**values).prefix_with("IGNORE")
    else:
        insert = sqlite_insert if dialect == "sqlite" else pg_insert
        stmt = (
            insert(SqlAssistantProfile)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["workspace_id", "owner_user_id"])
        )
    result = cast(CursorResult[tuple[object]], session.execute(stmt))
    return result.rowcount == 1


class AssistantProfileStore:
    """Reads and writes the per-person Otto bindings in the current workspace."""

    def __init__(self, storage_location: str, *, clock: Callable[[], int] = now_epoch) -> None:
        """Initialize the store.

        :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
        :param clock: Unix epoch seconds now; injected so tests can age a lease.
        """
        self._engine = get_or_create_engine(storage_location)
        self._clock = clock
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.assistant_profiles"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.assistant_profiles", immediate=True
        )

    def get(self, owner_user_id: str) -> AssistantProfile | None:
        """Return *owner_user_id*'s binding, or ``None`` when they have none yet."""
        stmt = select(SqlAssistantProfile).where(
            SqlAssistantProfile.workspace_id == current_workspace_id(),
            SqlAssistantProfile.owner_user_id == owner_user_id,
        )
        with self._session("read_assistant_profile") as session:
            row = session.scalar(stmt)
            return None if row is None else _to_profile(row)

    def bound_owners(
        self, *, after: tuple[int, str] | None = None, limit: int = 100
    ) -> list[tuple[int, str]]:
        """People in every workspace whose Otto is on and bound, as ``(workspace_id, owner)``.

        :param after: The last pair of the previous page; pages are ordered by that pair.
        """
        stmt = select(SqlAssistantProfile.workspace_id, SqlAssistantProfile.owner_user_id).where(
            SqlAssistantProfile.session_id.is_not(None),
            SqlAssistantProfile.enabled.is_(True),
        )
        if after is not None:
            workspace_id, owner = after
            stmt = stmt.where(
                or_(
                    SqlAssistantProfile.workspace_id > workspace_id,
                    and_(
                        SqlAssistantProfile.workspace_id == workspace_id,
                        SqlAssistantProfile.owner_user_id > owner,
                    ),
                )
            )
        stmt = stmt.order_by(
            SqlAssistantProfile.workspace_id, SqlAssistantProfile.owner_user_id
        ).limit(limit)
        with self._session("discover_bound_assistant_owners") as session:
            return [(workspace, owner) for workspace, owner in session.execute(stmt).all()]

    def claim(self, owner_user_id: str) -> AssistantClaim:
        """Take the right to create *owner_user_id*'s Otto session, or report it bound or busy.

        The first caller inserts the row and gets the claim. Later callers get the bound
        session, or no claim while an earlier one's lease is still fresh.
        """
        now = self._clock()

        def write(session: Session) -> AssistantClaim:
            require_active_account(session, owner_user_id)
            inserted = _insert_if_missing(
                session,
                {
                    "workspace_id": current_workspace_id(),
                    "owner_user_id": owner_user_id,
                    "session_id": None,
                    "enabled": True,
                    "last_seen_position": 0,
                    "created_at": now,
                    "updated_at": now,
                },
            )
            if inserted:
                return AssistantClaim(session_id=None, claimed=True)
            row = session.get(
                SqlAssistantProfile,
                (current_workspace_id(), owner_user_id),
                with_for_update=True,
            )
            if row is None:
                raise OmnigentError("Otto's profile is missing", code=ErrorCode.CONFLICT)
            if row.session_id is not None:
                return AssistantClaim(session_id=row.session_id, claimed=False)
            if row.updated_at > now - PROVISIONING_LEASE_S:
                return AssistantClaim(session_id=None, claimed=False)
            row.updated_at = now
            return AssistantClaim(session_id=None, claimed=True)

        return run_write_transaction(self._session_immediate, "claim_assistant_profile", write)

    def bind(self, owner_user_id: str, session_id: str) -> str:
        """Record *session_id* as the owner's Otto session, unless one is already bound.

        :returns: The owner's bound session. It differs from *session_id* only when
            another claimant bound first.
        """
        now = self._clock()

        def write(session: Session) -> str:
            row = session.get(
                SqlAssistantProfile,
                (current_workspace_id(), owner_user_id),
                with_for_update=True,
            )
            if row is None:
                raise OmnigentError("Otto's profile is missing", code=ErrorCode.CONFLICT)
            bound = row.session_id
            if bound is None:
                row.session_id = session_id
                row.updated_at = now
                return session_id
            return bound

        return run_write_transaction(self._session_immediate, "bind_assistant_profile", write)

    def release(self, owner_user_id: str) -> None:
        """Expire an unbound claim so the next open provisions at once."""

        def write(session: Session) -> None:
            session.execute(
                update(SqlAssistantProfile)
                .where(
                    SqlAssistantProfile.workspace_id == current_workspace_id(),
                    SqlAssistantProfile.owner_user_id == owner_user_id,
                    SqlAssistantProfile.session_id.is_(None),
                )
                .values(updated_at=0)
            )

        run_write_transaction(self._session_immediate, "release_assistant_profile", write)

    def get_settings(self, owner_user_id: str) -> dict[str, Any]:
        """Otto's settings document for *owner_user_id*; ``{}`` when none is stored."""
        stmt = select(SqlAssistantProfile.settings).where(
            SqlAssistantProfile.workspace_id == current_workspace_id(),
            SqlAssistantProfile.owner_user_id == owner_user_id,
        )
        with self._session("read_assistant_settings") as session:
            return _decode_settings(session.scalar(stmt))

    def update_settings(
        self,
        owner_user_id: str,
        change: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Replace the settings document with ``change(current)``, under the row's lock.

        A person's first settings write creates the row unclaimed and already expired, so
        their first open still provisions Otto. The document is refused (``CONFLICT``)
        when its stored form exceeds the column's bound.

        :returns: The stored document.
        """
        now = self._clock()

        def write(session: Session) -> dict[str, Any]:
            require_active_account(session, owner_user_id)
            _insert_if_missing(
                session,
                {
                    "workspace_id": current_workspace_id(),
                    "owner_user_id": owner_user_id,
                    "session_id": None,
                    "enabled": True,
                    "last_seen_position": 0,
                    "created_at": now,
                    "updated_at": 0,
                },
            )
            row = session.get(
                SqlAssistantProfile,
                (current_workspace_id(), owner_user_id),
                with_for_update=True,
            )
            if row is None:
                raise OmnigentError("Otto's profile is missing", code=ErrorCode.CONFLICT)
            settings = change(_decode_settings(row.settings))
            serialized = json.dumps(settings, sort_keys=True, separators=(",", ":"))
            stored = encode(serialized) or b""
            if len(stored) > ASSISTANT_SETTINGS_MAX_STORED_BYTES:
                raise OmnigentError(
                    "Otto's settings are full; remove something first", code=ErrorCode.CONFLICT
                )
            row.settings = serialized
            return settings

        return run_write_transaction(self._session_immediate, "update_assistant_settings", write)

    def advance_last_seen(self, owner_user_id: str, position: int) -> None:
        """Move the seen position forward to *position*; an older one changes nothing."""

        def write(session: Session) -> None:
            require_active_account(session, owner_user_id)
            session.execute(
                update(SqlAssistantProfile)
                .where(
                    SqlAssistantProfile.workspace_id == current_workspace_id(),
                    SqlAssistantProfile.owner_user_id == owner_user_id,
                    SqlAssistantProfile.last_seen_position < position,
                )
                .values(last_seen_position=position)
            )

        run_write_transaction(self._session_immediate, "advance_assistant_seen", write)
