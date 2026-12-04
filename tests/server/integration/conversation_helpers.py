"""Database setup operations for session integration tests."""

from sqlalchemy import update

from omnigent.db.db_models import SqlConversation
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker


def set_created_at(db_uri: str, session_id: str, epoch: int) -> None:
    session_maker = make_named_managed_session_maker(
        get_or_create_engine(db_uri), query_name_prefix="test.conversations"
    )
    with session_maker("set_created_at") as session:
        session.execute(
            update(SqlConversation)
            .where(SqlConversation.id == session_id)
            .values(created_at=epoch)
        )
