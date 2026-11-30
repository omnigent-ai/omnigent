"""Migration ``c4f825f5c11a`` binds tasks that continue a role's session to that role."""

from __future__ import annotations

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


def test_tasks_continuing_a_role_session_are_bound_to_the_role(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'roles.db'}"
    get_or_create_engine(uri)
    projects = SqlAlchemyProjectStore(uri)
    tasks = SqlAlchemyScheduledTaskStore(uri)
    project = projects.create(uuid.uuid4().hex, "zz-roles", None)
    other = projects.create(uuid.uuid4().hex, "zz-other", None)
    role = projects.create_identity(project.id, uuid.uuid4().hex, user_id=None, name="Monitor")
    role_session, other_session = uuid.uuid4().hex, uuid.uuid4().hex
    projects.set_identity_session(
        project.id, role.id, role_session, user_id=None, expected_session_id=None
    )

    def task(name: str, **fields) -> str:
        return tasks.create(
            scheduled_task_id=uuid.uuid4().hex,
            name=name,
            prompt="zz",
            rrule="FREQ=DAILY",
            user_id=None,
            agent_id=uuid.uuid4().hex,
            timezone="UTC",
            **fields,
        ).id

    bound = task("role", project_id=project.id, session_mode="continue", session_id=role_session)
    elsewhere = task(
        "other project", project_id=other.id, session_mode="continue", session_id=role_session
    )
    plain = task("plain", project_id=project.id, session_mode="continue", session_id=other_session)
    fresh = task("new", project_id=project.id)

    clear_engine_cache()
    cfg = _build_alembic_config(uri)
    engine = sa.create_engine(uri)
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "c9e5a3b7d2f4")
        columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
        assert "project_identity_id" not in columns
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "c4f825f5c11a")
    finally:
        engine.dispose()
        clear_engine_cache()

    after = SqlAlchemyScheduledTaskStore(uri)
    assert after.get(bound).project_identity_id == role.id
    for unbound in (elsewhere, plain, fresh):
        assert after.get(unbound).project_identity_id is None
    # The continue binding stays, so an older binary keeps continuing the role's session.
    assert (after.get(bound).session_mode, after.get(bound).session_id) == (
        "continue",
        role_session,
    )
