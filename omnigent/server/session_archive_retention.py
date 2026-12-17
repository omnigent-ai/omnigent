"""Archive inactive sessions after a configured retention period.

The policy defaults to disabled. Inactivity is the persisted
``conversations.updated_at`` timestamp. A sweep archives only: it sets the
existing archive flag, stamps ``omnigent.archived_at`` and
``omnigent.archived_by=retention``, and leaves the transcript, grants, and
other labels in place so a normal unarchive still works.

Busy sessions (running work, waiting on the user, or an outstanding approval)
are never archived. Pinned, shared, project-filed, and ``omnigent.retain``
sessions are always kept. The per-session claim is a conditional false→true
transition, so overlapping sweeps cannot archive a session twice or reset its
archive clock.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPreference, current_workspace_id, workspace_scope
from omnigent.db.utils import now_epoch, run_write_transaction
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import (
    PROJECT_LABEL_KEY,
    RetentionCandidate,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_logger = logging.getLogger(__name__)

# Explicit opt-out. Users set it through the normal session-label API.
RETAIN_LABEL_KEY = "omnigent.retain"
_PREFERENCE_KEY = "session_archive_retention"
_SECONDS_PER_DAY = 24 * 60 * 60
_PAGE_SIZE = 200
_MIN_INACTIVE_DAYS = 1
_MAX_INACTIVE_DAYS = 3650
_SWEEP_INTERVAL_S = 15 * 60

_BUSY_WORK = frozenset({"running"})
_PENDING_INPUT = frozenset({"waiting"})


@dataclass(frozen=True)
class SessionArchiveRetentionPolicy:
    """Stored retention policy for one user in one workspace.

    :param enabled: When false, sweeps archive nothing.
    :param inactive_days: Days without activity before a session is eligible.
        ``None`` until a period is configured.
    """

    enabled: bool = False
    inactive_days: int | None = None


def default_policy() -> SessionArchiveRetentionPolicy:
    """Return the disabled policy used when nothing has been saved."""
    return SessionArchiveRetentionPolicy()


def _should_archive(candidate: RetentionCandidate, *, memory_pending: bool = False) -> bool:
    """Return whether an inactive session is safe to archive."""
    statuses = set(candidate.tree_live_statuses)
    if statuses & _BUSY_WORK:
        return False
    if memory_pending or statuses & _PENDING_INPUT or candidate.tree_pending_elicitation_count > 0:
        return False
    if candidate.pinned or candidate.shared:
        return False
    label_keys = set(candidate.label_keys)
    if candidate.project_id is not None or PROJECT_LABEL_KEY in label_keys:
        return False
    if RETAIN_LABEL_KEY in label_keys:
        return False
    return True


def _memory_pending(candidate: RetentionCandidate) -> bool:
    """Whether this process has pending composer input or an approval prompt."""
    from omnigent.runtime import pending_elicitations, pending_inputs

    for session_id in candidate.tree_ids:
        if (
            pending_inputs.has_pending(session_id)
            or pending_elicitations.count_for(session_id) > 0
        ):
            return True
    return False


def _decode_policy(raw: str | None) -> SessionArchiveRetentionPolicy:
    """Parse a stored policy. Corrupt or partial JSON falls back to disabled."""
    if not raw:
        return default_policy()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        _logger.warning("ignoring unreadable session archive retention policy")
        return default_policy()
    if not isinstance(payload, dict):
        return default_policy()
    inactive_days = payload.get("inactive_days")
    if inactive_days is not None and (
        isinstance(inactive_days, bool)
        or not isinstance(inactive_days, int)
        or not _MIN_INACTIVE_DAYS <= inactive_days <= _MAX_INACTIVE_DAYS
    ):
        inactive_days = None
    enabled = bool(payload.get("enabled")) and inactive_days is not None
    return SessionArchiveRetentionPolicy(enabled=enabled, inactive_days=inactive_days)


def _encode_policy(policy: SessionArchiveRetentionPolicy) -> str:
    """Serialize a policy for the preferences table."""
    return json.dumps(
        {
            "enabled": policy.enabled,
            "inactive_days": policy.inactive_days,
        },
        separators=(",", ":"),
    )


class SessionArchiveRetentionService:
    """Read and apply one user's inactive-session archive policy."""

    def __init__(
        self,
        store: SqlAlchemyConversationStore,
        *,
        enforce_ownership: bool,
        clock: Callable[[], int] = now_epoch,
    ) -> None:
        self.store = store
        self._enforce_ownership = enforce_ownership
        self._clock = clock

    def get_policy(self, user_id: str | None) -> SessionArchiveRetentionPolicy:
        """Return the caller's policy, or the disabled default when unset."""
        return _decode_policy(self._read_preference(self._user(user_id)))

    def save_policy(
        self,
        user_id: str | None,
        policy: SessionArchiveRetentionPolicy,
    ) -> SessionArchiveRetentionPolicy:
        """Replace the caller's retention period and enabled flag."""
        owner = self._user(user_id)
        stored = SessionArchiveRetentionPolicy(
            enabled=policy.enabled and policy.inactive_days is not None,
            inactive_days=policy.inactive_days,
        )
        self._write_preference(owner, stored)
        return stored

    def apply(self, user_id: str | None, *, now: int | None = None) -> int:
        """Archive eligible sessions when the policy is enabled.

        Disabled policies and policies without a period return 0 without writing.
        :returns: Number of sessions this call archived.
        """
        owner = self._user(user_id)
        policy = self.get_policy(owner)
        reference = self._clock() if now is None else now
        if not policy.enabled or policy.inactive_days is None:
            return 0
        cutoff = reference - policy.inactive_days * _SECONDS_PER_DAY
        archived_count = 0
        cursor: tuple[int, str] | None = None
        while True:
            page = self.store.list_retention_candidates(
                owner_user_id=owner,
                cutoff=cutoff,
                enforce_ownership=self._enforce_ownership,
                limit=_PAGE_SIZE,
                after=cursor,
            )
            if not page:
                break
            for candidate in page:
                if not _should_archive(
                    candidate,
                    memory_pending=_memory_pending(candidate),
                ):
                    continue
                if self.store.claim_retention_archive(
                    candidate.id,
                    cutoff=cutoff,
                    now=reference,
                ):
                    archived_count += 1
            if len(page) < _PAGE_SIZE:
                break
            last = page[-1]
            cursor = (last.updated_at, last.id)
        if archived_count:
            _logger.info(
                "session archive retention archived %s session(s) for %s",
                archived_count,
                owner,
            )
        return archived_count

    def list_enabled_policies(self) -> list[tuple[int, str, SessionArchiveRetentionPolicy]]:
        """Return enabled policies across workspaces for the sweep."""
        with self.store._session("list_session_archive_retention_policies") as session:
            rows = session.execute(
                select(
                    SqlPreference.workspace_id,
                    SqlPreference.user_id,
                    SqlPreference.value,
                ).where(SqlPreference.key == _PREFERENCE_KEY)
            ).all()
        enabled: list[tuple[int, str, SessionArchiveRetentionPolicy]] = []
        for workspace_id, user_id, raw in rows:
            policy = _decode_policy(raw)
            if policy.enabled and policy.inactive_days is not None:
                enabled.append((workspace_id, user_id, policy))
        return enabled

    def _user(self, user_id: str | None) -> str:
        return RESERVED_USER_LOCAL if user_id is None else user_id

    def _read_preference(self, user_id: str) -> str | None:
        with self.store._session("read_session_archive_retention") as session:
            return session.scalar(
                select(SqlPreference.value).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                    SqlPreference.key == _PREFERENCE_KEY,
                )
            )

    def _write_preference(self, user_id: str, policy: SessionArchiveRetentionPolicy) -> None:
        payload = _encode_policy(policy)

        def write(session: Session) -> None:
            row = self._locked_preference(session, user_id)
            if row is None:
                session.add(
                    SqlPreference(
                        workspace_id=current_workspace_id(),
                        user_id=user_id,
                        key=_PREFERENCE_KEY,
                        value=payload,
                    )
                )
            else:
                row.value = payload

        run_write_transaction(
            self.store._session_immediate,
            "save_session_archive_retention",
            write,
        )

    def _locked_preference(self, session: Session, user_id: str) -> SqlPreference | None:
        query = select(SqlPreference).where(
            SqlPreference.workspace_id == current_workspace_id(),
            SqlPreference.user_id == user_id,
            SqlPreference.key == _PREFERENCE_KEY,
        )
        if self.store._engine.dialect.name != "sqlite":
            query = query.with_for_update()
        return session.scalar(query)


class SessionArchiveRetentionSweeper:
    """Periodically apply every enabled retention policy."""

    def __init__(
        self,
        service: SessionArchiveRetentionService,
        *,
        interval_s: int = _SWEEP_INTERVAL_S,
        clock: Callable[[], int] = now_epoch,
    ) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be positive")
        self._service = service
        self._interval_s = interval_s
        self._clock = clock
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the sweep loop. A second start while running does nothing."""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="session-archive-retention")

    async def shutdown(self) -> None:
        """Cancel the sweep loop and wait for it to finish."""
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def sweep_once(self) -> int:
        """Apply every enabled policy once. Returns how many sessions were archived."""
        policies = await asyncio.to_thread(self._service.list_enabled_policies)
        archived = 0
        now = self._clock()
        for workspace_id, user_id, _policy in policies:
            archived += await asyncio.to_thread(
                self._apply_for_user,
                workspace_id,
                user_id,
                now,
            )
        return archived

    def _apply_for_user(self, workspace_id: int, user_id: str, now: int) -> int:
        with workspace_scope(workspace_id):
            return self._service.apply(user_id, now=now)

    async def _run(self) -> None:
        while True:
            try:
                archived = await self.sweep_once()
                if archived:
                    _logger.info(
                        "session archive retention sweep archived %s session(s)",
                        archived,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("session archive retention sweep failed; retrying later")
            await asyncio.sleep(self._interval_s)
