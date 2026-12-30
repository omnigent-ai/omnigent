"""Record how scheduled runs end, and read back what their rows say."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa

from omnigent.db.db_models import SqlScheduledTaskRun
from omnigent.db.enum_codecs import (
    decode_scheduled_task_run_delivery_stage,
    decode_scheduled_task_run_execution_outcome,
)
from omnigent.server import session_live_state
from omnigent.server.feature_flags import Feature
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.import_host_harness import serving_features


@contextmanager
def recording_run_outcomes(
    conversations: ConversationStore, runs: SqlAlchemyScheduledTaskStore
) -> Iterator[None]:
    """Settle runs in *runs* with ``scheduled_run_outcomes`` on; exits once they are written."""
    session_live_state.configure(conversations, runs)
    try:
        with serving_features({Feature.SCHEDULED_RUN_OUTCOMES}):
            yield
            session_live_state.submit("test barrier", lambda: None).result(timeout=10)
    finally:
        session_live_state.configure(None)


def recorded_outcome(
    runs: SqlAlchemyScheduledTaskStore, run_id: str
) -> tuple[str | None, str | None]:
    """A run's ``(execution_outcome, delivery_stage)``, each ``None`` when not recorded."""
    with runs._engine.connect() as connection:
        outcome, stage = connection.execute(
            sa.select(
                SqlScheduledTaskRun.execution_outcome, SqlScheduledTaskRun.delivery_stage
            ).where(SqlScheduledTaskRun.id == run_id)
        ).one()
    return (
        None if outcome is None else decode_scheduled_task_run_execution_outcome(outcome),
        None if stage is None else decode_scheduled_task_run_delivery_stage(stage),
    )
