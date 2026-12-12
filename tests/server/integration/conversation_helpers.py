"""Database setup operations for session integration tests."""

from sqlalchemy import update

from omnigent.db.db_models import SqlConversation
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker


def _set_timestamp(db_uri: str, session_id: str, column: str, epoch: int) -> None:
    session_maker = make_named_managed_session_maker(
        get_or_create_engine(db_uri), query_name_prefix="test.conversations"
    )
    with session_maker(f"set_{column}") as session:
        session.execute(
            update(SqlConversation).where(SqlConversation.id == session_id).values({column: epoch})
        )


def set_created_at(db_uri: str, session_id: str, epoch: int) -> None:
    _set_timestamp(db_uri, session_id, "created_at", epoch)


def set_updated_at(db_uri: str, session_id: str, epoch: int) -> None:
    _set_timestamp(db_uri, session_id, "updated_at", epoch)
