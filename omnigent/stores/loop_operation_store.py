"""Indexed, leased recovery of loop lifecycle operations."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, fields
from enum import IntEnum

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlLoopOperation, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)


class LoopOperationKind(IntEnum):
    ARM = 1
    MOVE = 2


class LoopOperationPhase(IntEnum):
    PREPARING = 1
    HANDING_OFF = 2
    COMMITTED = 3
    ABORTED = 4
    ROLLING_BACK = 5


LOOP_OPERATION_TIMEOUT = 60
LOOP_OPERATION_RETENTION = 86400


@dataclass(frozen=True)
class LoopOperation:
    workspace_id: int
    id: str
    request_id: str
    session_id: str
    user_id: str | None
    kind: int
    phase: int
    target_id: str
    previous_timer_id: str | None
    source_runner_id: str | None
    marker: str | None
    deadline: int
    next_attempt_at: int
    lease_token: str
    created_at: int
    updated_at: int


def operation_from_row(row: SqlLoopOperation) -> LoopOperation:
    return LoopOperation(
        **{field.name: getattr(row, field.name) for field in fields(LoopOperation)}
    )


def new_loop_operation(
    operation_id: str,
    request_id: str,
    session_id: str,
    user_id: str | None,
    *,
    kind: LoopOperationKind = LoopOperationKind.ARM,
    source_runner_id: str | None = None,
    marker: str | None = None,
) -> SqlLoopOperation:
    now = now_epoch()
    return SqlLoopOperation(
        workspace_id=current_workspace_id(),
        id=operation_id,
        request_id=request_id,
        session_id=session_id,
        user_id=user_id,
        kind=int(kind),
        phase=int(LoopOperationPhase.PREPARING),
        target_id=operation_id,
        source_runner_id=source_runner_id,
        marker=marker,
        deadline=now + LOOP_OPERATION_TIMEOUT,
        next_attempt_at=now + LOOP_OPERATION_TIMEOUT,
        lease_token=uuid.uuid4().hex,
        created_at=now,
        updated_at=now,
    )


class LoopOperationStore:
    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.loop_operation_store", immediate=True
        )

    def get(self, operation_id: str) -> LoopOperation | None:
        with self._session("get_operation") as session:
            row = session.get(SqlLoopOperation, (current_workspace_id(), operation_id))
            return operation_from_row(row) if row is not None else None

    def by_request(self, request_id: str) -> LoopOperation | None:
        with self._session("get_request") as session:
            row = session.scalar(
                select(SqlLoopOperation).where(
                    SqlLoopOperation.workspace_id == current_workspace_id(),
                    SqlLoopOperation.request_id == request_id,
                )
            )
            return operation_from_row(row) if row is not None else None

    def create_move(
        self, target: str, source: str, user_id: str | None, runner_id: str | None, marker: str
    ) -> LoopOperation:
        def write(session: Session) -> LoopOperation:
            row = new_loop_operation(
                target,
                target,
                source,
                user_id,
                kind=LoopOperationKind.MOVE,
                source_runner_id=runner_id,
                marker=marker,
            )
            session.add(row)
            return operation_from_row(row)

        return run_write_transaction(self._session, "prepare_move", write)

    def transition(
        self,
        operation: LoopOperation,
        phase: LoopOperationPhase,
        *,
        previous_timer_id: str | None = None,
    ) -> LoopOperation | None:
        now = now_epoch()
        terminal = phase in (LoopOperationPhase.COMMITTED, LoopOperationPhase.ABORTED)

        def write(session: Session) -> LoopOperation | None:
            row = session.get(
                SqlLoopOperation, (operation.workspace_id, operation.id), with_for_update=True
            )
            if (
                row is None
                or row.lease_token != operation.lease_token
                or row.phase != operation.phase
            ):
                return None
            row.phase = int(phase)
            row.previous_timer_id = previous_timer_id
            row.updated_at = now
            row.next_attempt_at = now + (
                LOOP_OPERATION_RETENTION if terminal else LOOP_OPERATION_TIMEOUT
            )
            return operation_from_row(row)

        return run_write_transaction(self._session, "transition_operation", write)

    def due(self, phase: LoopOperationPhase, now: int, limit: int = 32) -> list[LoopOperation]:
        with self._session("discover_operations") as session:
            rows = session.scalars(
                select(SqlLoopOperation)
                .where(
                    SqlLoopOperation.phase == int(phase),
                    SqlLoopOperation.next_attempt_at <= now,
                )
                .order_by(
                    SqlLoopOperation.next_attempt_at,
                    SqlLoopOperation.workspace_id,
                    SqlLoopOperation.id,
                )
                .limit(limit)
            )
            return [operation_from_row(row) for row in rows]

    def claim(self, operation: LoopOperation, now: int) -> LoopOperation | None:
        def write(session: Session) -> LoopOperation | None:
            row = session.get(
                SqlLoopOperation, (operation.workspace_id, operation.id), with_for_update=True
            )
            if row is None or row.phase != operation.phase or row.next_attempt_at > now:
                return None
            row.lease_token = uuid.uuid4().hex
            row.next_attempt_at = now + LOOP_OPERATION_TIMEOUT
            return operation_from_row(row)

        return run_write_transaction(self._session, "claim_operation", write)

    def forget(self, operation: LoopOperation) -> None:
        def write(session: Session) -> None:
            session.execute(
                delete(SqlLoopOperation).where(
                    SqlLoopOperation.workspace_id == operation.workspace_id,
                    SqlLoopOperation.id == operation.id,
                    SqlLoopOperation.lease_token == operation.lease_token,
                    SqlLoopOperation.phase == operation.phase,
                )
            )

        run_write_transaction(self._session, "purge_operation", write)
