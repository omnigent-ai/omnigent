"""Stored unsafe tasks for delete consent at harness boundaries."""

from uuid import uuid4

from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


def automation_delete_task(db_uri: str):
    """Create a task whose deletion must retain the harness consent gate."""
    return SqlAlchemyScheduledTaskStore(db_uri).create(
        uuid4().hex,
        "Saved work",
        "Review results",
        "FREQ=HOURLY",
        "owner@example.com",
        uuid4().hex,
        "UTC",
        session_mode="continue",
        session_id=uuid4().hex,
        permission_mode="bypassPermissions",
    )
