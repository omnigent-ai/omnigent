"""CockroachDB worker databases clone a schema bootstrapped from migrations."""

from __future__ import annotations

import os

import pytest
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from omnigent.db.db_models import ConversationBase, OmnigentBase
from omnigent.db.utils import _get_current_db_revision, _get_head_db_revision
from tests._helpers.crdb_schema_template import (
    TEMPLATE_DATABASE,
    clone_schema_template,
    schema_template_is_ready,
    wait_for_schema_template,
)

pytestmark = pytest.mark.skipif(
    "cockroachdb" not in os.environ.get("OMNIGENT_TEST_DB_URI", ""),
    reason="requires OMNIGENT_TEST_DB_URI pointing to CockroachDB",
)


def test_cloned_worker_schema_matches_bootstrapped_template() -> None:
    """The CI template is produced by the real bootstrap; clones must match it."""
    base_uri = os.environ["OMNIGENT_TEST_DB_URI"]
    wait_for_schema_template(base_uri)
    assert schema_template_is_ready(base_uri)

    clone_name = f"omnigent_schema_clone_{os.environ.get('PYTEST_XDIST_WORKER', 'w0')}"
    clone_schema_template(base_uri, clone_name)

    template = sa.create_engine(make_url(base_uri).set(database=TEMPLATE_DATABASE))
    clone = sa.create_engine(make_url(base_uri).set(database=clone_name))
    admin = sa.create_engine(base_uri, isolation_level="AUTOCOMMIT")
    try:
        template_inspector = inspect(template)
        clone_inspector = inspect(clone)
        expected_tables = set(OmnigentBase.metadata.tables) | set(ConversationBase.metadata.tables)
        assert expected_tables <= set(template_inspector.get_table_names())
        assert set(clone_inspector.get_table_names()) == set(template_inspector.get_table_names())
        for table in template_inspector.get_table_names():
            template_indexes = {
                (index["name"], tuple(index["column_names"]), index.get("unique"))
                for index in template_inspector.get_indexes(table)
            }
            clone_indexes = {
                (index["name"], tuple(index["column_names"]), index.get("unique"))
                for index in clone_inspector.get_indexes(table)
            }
            assert clone_indexes == template_indexes
        clone_uri = (
            make_url(base_uri).set(database=clone_name).render_as_string(hide_password=False)
        )
        template_uri = (
            make_url(base_uri)
            .set(database=TEMPLATE_DATABASE)
            .render_as_string(hide_password=False)
        )
        assert _get_current_db_revision(clone) == _get_head_db_revision(clone_uri)
        assert _get_current_db_revision(template) == _get_head_db_revision(template_uri)
        with clone.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(sa.text("DROP INDEX uq_project_tickets_number"))
            conn.execute(
                sa.text(
                    "CREATE UNIQUE INDEX uq_project_tickets_number "
                    "ON project_tickets (workspace_id, project_id, number)"
                )
            )
    finally:
        template.dispose()
        clone.dispose()
        quoted_clone = admin.dialect.identifier_preparer.quote(clone_name)
        with admin.connect() as conn:
            conn.execute(sa.text(f"DROP DATABASE IF EXISTS {quoted_clone} CASCADE"))
        admin.dispose()
