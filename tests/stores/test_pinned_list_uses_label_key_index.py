"""The pinned-sessions list finds a viewer's pins through the label-key index."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from omnigent.stores.conversation_store import pinned_label_key
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_VIEWER = "viewer@example.com"


def test_pinned_list_seeks_labels_by_key_instead_of_scanning(db_uri: str) -> None:
    if not db_uri.startswith("sqlite"):
        pytest.skip("The plan check uses SQLite's EXPLAIN syntax.")
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = uuid4().hex
    pinned = store.create_conversation(agent_id=agent_id)
    store.create_conversation(agent_id=agent_id)
    store.set_labels(pinned.id, {pinned_label_key(_VIEWER): "1", "omnigent.project": "demo"})

    statements: list[tuple[str, object]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany) -> None:
        if "conversation_labels" in statement:
            statements.append((statement, parameters))

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        page = store.list_conversations(pinned=True, pinned_owner=_VIEWER, limit=10)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)

    assert [conv.id for conv in page.data] == [pinned.id]
    pinned_queries = [(sql, params) for sql, params in statements if " IN (" in sql]
    assert pinned_queries, statements
    sql, params = pinned_queries[0]
    with store._engine.connect() as connection:
        plan = connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", params).all()
    plan_text = " | ".join(str(row[-1]) for row in plan)
    # The label lookup must seek on the viewer's pin keys, not only on the workspace.
    assert "ix_conversation_labels_key (workspace_id=? AND key=?)" in plan_text, plan_text
