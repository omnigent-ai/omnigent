"""The ticket number migration (``556955b32afa``) numbers existing tickets, reruns and reverses."""

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PRIOR_HEAD = "2559190c1924"
_THIS_REVISION = "556955b32afa"


def _ticket_row(workspace, project, ticket, created_at):
    return {
        "workspace_id": workspace,
        "project_id": project,
        "id": ticket,
        "title": b"t",
        "description": b"d",
        "status": 0,
        "tags": b"[]",
        "latest_update": b"u",
        "comment_count": 0,
        "next_event_position": 0,
        "created_at": created_at,
        "updated_at": created_at,
    }


def _numbers(connection):
    rows = connection.execute(
        sa.text("SELECT workspace_id, id, number FROM project_tickets")
    ).all()
    return {(workspace, bytes(ticket)): number for workspace, ticket, number in rows}


def test_migration_numbers_existing_tickets_in_creation_order_and_reruns(tmp_path):
    uri = f"sqlite:///{tmp_path / 'ticket-numbers.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    project = b"p" * 16
    # Two workspaces; in workspace 0 the two tickets created at time 5 order by ID.
    rows = [
        _ticket_row(0, project, b"c" * 16, 9),
        _ticket_row(0, project, b"b" * 16, 5),
        _ticket_row(0, b"q" * 16, b"a" * 16, 5),
        _ticket_row(7, project, b"d" * 16, 1),
    ]
    expected = {(0, b"a" * 16): 1, (0, b"b" * 16): 2, (0, b"c" * 16): 3, (7, b"d" * 16): 1}
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _PRIOR_HEAD)
            table = sa.Table("project_tickets", sa.MetaData(), autoload_with=connection)
            assert "number" not in table.c
            connection.execute(table.insert(), rows)

            command.upgrade(config, _THIS_REVISION)
            assert _numbers(connection) == expected
            counters = connection.execute(
                sa.text("SELECT workspace_id, last_number FROM project_ticket_counters")
            ).all()
            assert sorted(counters) == [(0, 3), (7, 1)]
            indexes = {
                index["name"]: index
                for index in sa.inspect(connection).get_indexes("project_tickets")
            }
            assert indexes["ux_project_tickets_number"]["unique"]

            # A run that stopped partway keeps the numbers it gave and continues after them.
            command.stamp(config, _PRIOR_HEAD)
            connection.execute(sa.text("DROP INDEX ux_project_tickets_number"))
            connection.execute(
                sa.text("UPDATE project_tickets SET number = NULL WHERE created_at = 9")
            )
            command.upgrade(config, _THIS_REVISION)
            assert _numbers(connection) == expected

            command.downgrade(config, _PRIOR_HEAD)
            assert "number" not in {
                column["name"] for column in sa.inspect(connection).get_columns("project_tickets")
            }
            assert "project_ticket_counters" not in sa.inspect(connection).get_table_names()
            command.upgrade(config, "head")
            assert _numbers(connection) == expected
    finally:
        engine.dispose()
        clear_engine_cache()
