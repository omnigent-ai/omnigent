"""Launch identity ownership and usage in the conversation metadata database."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, load_only

from omnigent.db.db_models import (
    SqlConversationMetadata,
    SqlLaunchPricingAdmission,
    SqlLaunchPricingContext,
    SqlLaunchUsageReceipt,
    current_workspace_id,
    normalize_uuid,
)
from omnigent.db.utils import NamedManagedSessionMaker, now_epoch, run_write_transaction
from omnigent.stores.conversation_store.launch_usage import (
    LaunchUsage,
    LaunchUsageResult,
    apply_launch_usage,
    encode_checkpoint,
    initial_checkpoint,
)

if TYPE_CHECKING:
    from omnigent.llms.context_window import ModelPricing

WRITING = 1
READY = 2
RETIRING = 3
_BATCH_SIZE = 100


class StaleLaunchReport(ValueError):
    """The report no longer owns the session's launch admission."""


@dataclass(frozen=True)
class LaunchContextRecord:
    """A server-allocated artifact owner, scoped to one workspace and session."""

    workspace_id: int
    conversation_id: str
    id: str
    invocation_id: str
    admission_id: str
    runner_id: str
    sequence: int
    identity_digest: bytes
    state: int
    write_finished: bool

    @property
    def artifact_key(self) -> str:
        """Derive a key exclusively from server-owned identifiers."""
        return f"launch-pricing/{self.workspace_id}/{self.conversation_id}/{self.id}.json"

    @classmethod
    def from_row(cls, row: SqlLaunchPricingContext) -> LaunchContextRecord:
        return cls(
            workspace_id=row.workspace_id,
            conversation_id=row.conversation_id,
            id=row.id,
            invocation_id=row.invocation_id,
            admission_id=row.admission_id,
            runner_id=row.runner_id,
            sequence=row.sequence,
            identity_digest=row.identity_digest,
            state=row.state,
            write_finished=row.write_finished,
        )


class ConversationLaunchPricingStore:
    """Share the conversation store's managed sessions and accounting transaction."""

    def __init__(
        self,
        read: NamedManagedSessionMaker,
        write: NamedManagedSessionMaker,
        *,
        supports_for_update: bool,
    ) -> None:
        self._read = read
        self._write = write
        self._supports_for_update = supports_for_update

    def _metadata(self, session: Session, conversation_id: str) -> SqlConversationMetadata | None:
        query = (
            select(SqlConversationMetadata)
            .options(
                load_only(
                    SqlConversationMetadata.id,
                    SqlConversationMetadata.runner_id,
                    SqlConversationMetadata.session_usage,
                    SqlConversationMetadata.launch_pricing_context_id,
                )
            )
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == conversation_id,
            )
        )
        if self._supports_for_update:
            query = query.with_for_update()
        return session.scalars(query).first()

    def _admission(
        self, session: Session, conversation_id: str
    ) -> SqlLaunchPricingAdmission | None:
        query = select(SqlLaunchPricingAdmission).where(
            SqlLaunchPricingAdmission.workspace_id == current_workspace_id(),
            SqlLaunchPricingAdmission.conversation_id == conversation_id,
        )
        if self._supports_for_update:
            query = query.with_for_update()
        return session.scalars(query).first()

    def _context(
        self, session: Session, conversation_id: str, context_id: str, *, lock: bool = True
    ) -> SqlLaunchPricingContext | None:
        query = select(SqlLaunchPricingContext).where(
            SqlLaunchPricingContext.workspace_id == current_workspace_id(),
            SqlLaunchPricingContext.conversation_id == conversation_id,
            SqlLaunchPricingContext.id == context_id,
        )
        if lock and self._supports_for_update:
            query = query.with_for_update()
        return session.scalars(query).first()

    def begin_admission(
        self, conversation_id: str, runner_id: str, *, reuse_current: bool = False
    ) -> str:
        """Issue a setup fence, or retain the bound runner's existing delegated fence."""

        def write(session: Session) -> str:
            metadata = self._metadata(session, conversation_id)
            if metadata is None or metadata.runner_id != runner_id:
                raise StaleLaunchReport("session runner binding changed")
            admission = self._admission(session, conversation_id)
            if admission is not None and admission.closed:
                raise StaleLaunchReport("session launch admission is closed")
            if reuse_current and admission is not None and admission.runner_id == runner_id:
                return admission.id
            admission_id = uuid4().hex
            if admission is None:
                session.add(
                    SqlLaunchPricingAdmission(
                        conversation_id=conversation_id,
                        id=admission_id,
                        runner_id=runner_id,
                        sequence=0,
                        current_context_id=None,
                        closed=False,
                    )
                )
            else:
                admission.id = admission_id
                admission.runner_id = runner_id
                admission.sequence = 0
                admission.current_context_id = None
            return admission_id

        return run_write_transaction(self._write, "launch_pricing_admit_session", write)

    def prepare(
        self,
        conversation_id: str,
        *,
        runner_id: str,
        admission_id: str,
        invocation_id: str,
        sequence: int,
        identity_digest: bytes,
        baseline: dict[str, int | float],
        historical: bool = False,
    ) -> tuple[LaunchContextRecord, bool]:
        """Persist ownership before allowing exactly one external artifact write."""
        if type(sequence) is not int or not 0 < sequence < 2**63:
            raise ValueError("invalid invocation sequence")
        if len(identity_digest) != 32:
            raise ValueError("invalid launch identity digest")
        normalized_conversation = normalize_uuid(conversation_id)
        normalized_invocation = normalize_uuid(invocation_id)
        normalized_admission = normalize_uuid(admission_id)
        if (
            normalized_conversation is None
            or normalized_invocation is None
            or normalized_admission is None
        ):
            raise ValueError("launch ownership identifiers are required")
        conversation_id = normalized_conversation
        invocation_id = normalized_invocation
        admission_id = normalized_admission
        checkpoint = initial_checkpoint(baseline)

        def write(session: Session) -> tuple[LaunchContextRecord, bool]:
            metadata = self._metadata(session, conversation_id)
            if metadata is None or metadata.runner_id != runner_id:
                raise StaleLaunchReport("session runner binding changed")
            admission = self._admission(session, conversation_id)
            if admission is None or admission.closed:
                raise StaleLaunchReport("session launch admission is closed")
            existing = session.scalars(
                select(SqlLaunchPricingContext).where(
                    SqlLaunchPricingContext.workspace_id == current_workspace_id(),
                    SqlLaunchPricingContext.conversation_id == conversation_id,
                    SqlLaunchPricingContext.invocation_id == invocation_id,
                )
            ).first()
            if existing is not None:
                if (
                    existing.runner_id != runner_id
                    or existing.identity_digest != identity_digest
                    or existing.sequence != sequence
                    or existing.state == RETIRING
                ):
                    raise StaleLaunchReport("invocation identity cannot be replaced")
                # A lost acknowledgement may recover its old identity, never republish it.
                return LaunchContextRecord.from_row(existing), False
            if admission.id != admission_id or admission.runner_id != runner_id:
                raise StaleLaunchReport("launch setup was superseded")
            if historical and sequence >= admission.sequence:
                raise StaleLaunchReport("historical invocation must precede the current launch")
            if not historical and sequence <= admission.sequence:
                raise StaleLaunchReport("a newer invocation was already reported")
            row = SqlLaunchPricingContext(
                workspace_id=current_workspace_id(),
                conversation_id=conversation_id,
                id=uuid4().hex,
                invocation_id=invocation_id,
                admission_id=admission_id,
                runner_id=runner_id,
                sequence=sequence,
                identity_digest=identity_digest,
                state=WRITING,
                write_finished=False,
                checkpoint=checkpoint,
                cleanup_at=now_epoch() + 300,
            )
            session.add(row)
            if not historical:
                admission.sequence = sequence
                admission.current_context_id = row.id
            return LaunchContextRecord.from_row(row), True

        return run_write_transaction(self._write, "launch_pricing_reserve_artifact", write)

    def finish_write(
        self, conversation_id: str, context_id: str, *, write_finished: bool
    ) -> LaunchContextRecord:
        """Publish only the latest admitted launch, retaining late usage's original record."""

        def write(session: Session) -> LaunchContextRecord:
            metadata = self._metadata(session, conversation_id)
            admission = self._admission(session, conversation_id)
            row = self._context(session, conversation_id, context_id)
            if row is None:
                raise StaleLaunchReport("launch artifact owner is gone")
            row.write_finished = row.write_finished or write_finished
            if (
                metadata is None
                or admission is None
                or admission.closed
                or metadata.runner_id != row.runner_id
                or row.state == RETIRING
            ):
                row.state = RETIRING
                row.cleanup_at = now_epoch()
            elif row.state == WRITING:
                row.state = READY
                row.cleanup_at = None
                if admission.id == row.admission_id and admission.current_context_id == row.id:
                    metadata.launch_pricing_context_id = row.id
            return LaunchContextRecord.from_row(row)

        return run_write_transaction(self._write, "launch_pricing_publish_identity", write)

    def get(self, conversation_id: str, context_id: str) -> LaunchContextRecord | None:
        """Look up one owned record; retired invocations remain readable until deletion."""
        with self._read("launch_pricing_read_identity") as session:
            row = self._context(session, conversation_id, context_id, lock=False)
            return LaunchContextRecord.from_row(row) if row is not None else None

    def history_before(
        self, conversation_id: str, *, runner_id: str, admission_id: str
    ) -> int | None:
        """Read the current admission's boundary independently of recovered receipts."""
        query = (
            select(SqlLaunchPricingAdmission.sequence)
            .join(
                SqlConversationMetadata,
                (SqlConversationMetadata.workspace_id == SqlLaunchPricingAdmission.workspace_id)
                & (SqlConversationMetadata.id == SqlLaunchPricingAdmission.conversation_id),
            )
            .where(
                SqlLaunchPricingAdmission.workspace_id == current_workspace_id(),
                SqlLaunchPricingAdmission.conversation_id == conversation_id,
                SqlLaunchPricingAdmission.id == admission_id,
                SqlLaunchPricingAdmission.runner_id == runner_id,
                SqlLaunchPricingAdmission.closed.is_(False),
                SqlConversationMetadata.runner_id == runner_id,
            )
        )
        with self._read("launch_pricing_read_history_boundary") as session:
            return session.scalar(query)

    def account_usage(
        self,
        conversation_id: str,
        context_id: str,
        report: LaunchUsage,
        pricing: ModelPricing | None,
    ) -> LaunchUsageResult | None:
        """Commit counters, deduplication and per-invocation checkpoints atomically."""

        def write(session: Session) -> LaunchUsageResult | None:
            metadata = self._metadata(session, conversation_id)
            if metadata is None:
                return None
            row = self._context(session, conversation_id, context_id)
            if row is None or row.state != READY:
                return None
            current = json.loads(metadata.session_usage) if metadata.session_usage else {}
            if report.mode == "delta":
                report_key = hashlib.sha256(str(report.report_id).encode("utf-8")).digest()
                key = (current_workspace_id(), conversation_id, context_id, report_key)
                if session.get(SqlLaunchUsageReceipt, key) is not None:
                    return LaunchUsageResult(current, 0.0, False)
                session.add(
                    SqlLaunchUsageReceipt(
                        conversation_id=conversation_id,
                        context_id=context_id,
                        report_key=report_key,
                    )
                )
            checkpoint = json.loads(row.checkpoint)
            cost_delta = apply_launch_usage(current, checkpoint, report, pricing)
            row.checkpoint = encode_checkpoint(checkpoint)
            metadata.session_usage = json.dumps(current, allow_nan=False)
            return LaunchUsageResult(current, cost_delta, True)

        return run_write_transaction(self._write, "launch_pricing_account_usage", write)

    def close_session(self, conversation_id: str) -> None:
        """Fence all future publications before walking the session's bounded history."""

        def write(session: Session) -> None:
            metadata = self._metadata(session, conversation_id)
            admission = self._admission(session, conversation_id)
            if admission is not None:
                admission.closed = True
            elif metadata is not None:
                session.add(
                    SqlLaunchPricingAdmission(
                        conversation_id=conversation_id,
                        id=uuid4().hex,
                        runner_id=metadata.runner_id or "",
                        sequence=0,
                        current_context_id=None,
                        closed=True,
                    )
                )

        run_write_transaction(self._write, "launch_pricing_close_session", write)

    def retire_session_page(self, conversation_id: str, after: str | None = None) -> str | None:
        """Schedule artifact cleanup in primary-key order, at most one page per transaction."""

        def write(session: Session) -> str | None:
            query = select(SqlLaunchPricingContext).where(
                SqlLaunchPricingContext.workspace_id == current_workspace_id(),
                SqlLaunchPricingContext.conversation_id == conversation_id,
            )
            if after is not None:
                query = query.where(SqlLaunchPricingContext.id > after)
            query = query.order_by(SqlLaunchPricingContext.id).limit(_BATCH_SIZE)
            if self._supports_for_update:
                query = query.with_for_update()
            rows = list(session.scalars(query))
            for row in rows:
                row.state = RETIRING
                row.cleanup_at = now_epoch()
            return rows[-1].id if len(rows) == _BATCH_SIZE else None

        return run_write_transaction(self._write, "launch_pricing_retire_session_page", write)

    def cleanup_page_across_workspaces(self) -> list[LaunchContextRecord]:
        """Read one system-maintenance batch through the time/workspace/owner index."""
        with self._read("launch_pricing_find_cleanup") as session:
            rows = session.scalars(
                select(SqlLaunchPricingContext)
                .where(
                    SqlLaunchPricingContext.cleanup_at <= now_epoch(),
                )
                .order_by(
                    SqlLaunchPricingContext.cleanup_at,
                    SqlLaunchPricingContext.workspace_id,
                    SqlLaunchPricingContext.conversation_id,
                    SqlLaunchPricingContext.id,
                )
                .limit(_BATCH_SIZE)
            )
            return [LaunchContextRecord.from_row(row) for row in rows]

    def claim_cleanup(self, conversation_id: str, context_id: str) -> LaunchContextRecord | None:
        """Retire an expired writer before deletion so its late completion cannot publish."""

        def write(session: Session) -> LaunchContextRecord | None:
            row = self._context(session, conversation_id, context_id)
            if row is None or row.cleanup_at is None or row.cleanup_at > now_epoch():
                return None
            if row.state not in {WRITING, RETIRING}:
                return None
            row.state = RETIRING
            return LaunchContextRecord.from_row(row)

        return run_write_transaction(self._write, "launch_pricing_claim_cleanup", write)

    def finish_cleanup(self, conversation_id: str, context_id: str) -> None:
        """Keep intent for an interrupted write that could still create a late object."""

        def write(session: Session) -> None:
            row = self._context(session, conversation_id, context_id)
            if row is None or row.state != RETIRING:
                return
            if not row.write_finished:
                row.cleanup_at = now_epoch() + 60
                return
            keys = list(
                session.scalars(
                    select(SqlLaunchUsageReceipt.report_key)
                    .where(
                        SqlLaunchUsageReceipt.workspace_id == current_workspace_id(),
                        SqlLaunchUsageReceipt.conversation_id == conversation_id,
                        SqlLaunchUsageReceipt.context_id == context_id,
                    )
                    .order_by(SqlLaunchUsageReceipt.report_key)
                    .limit(_BATCH_SIZE)
                )
            )
            if keys:
                session.execute(
                    delete(SqlLaunchUsageReceipt).where(
                        SqlLaunchUsageReceipt.workspace_id == current_workspace_id(),
                        SqlLaunchUsageReceipt.conversation_id == conversation_id,
                        SqlLaunchUsageReceipt.context_id == context_id,
                        SqlLaunchUsageReceipt.report_key.in_(keys),
                    )
                )
            if len(keys) < _BATCH_SIZE:
                session.delete(row)
            else:
                row.cleanup_at = now_epoch() + 1

        run_write_transaction(self._write, "launch_pricing_finish_cleanup", write)

    def defer_cleanup(self, conversation_id: str, context_id: str) -> None:
        """A failed backend delete must not starve other due artifact owners."""

        def write(session: Session) -> None:
            row = self._context(session, conversation_id, context_id)
            if row is not None and row.state == RETIRING:
                row.cleanup_at = now_epoch() + 60

        run_write_transaction(self._write, "launch_pricing_defer_cleanup", write)
