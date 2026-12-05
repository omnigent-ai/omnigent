"""Guard separate-store preparation states: a ready primary DB can hide conversation writes."""

from pathlib import Path

import pytest
import sqlalchemy as sa

from omnigent.db import utils
from omnigent.db.db_models import ConversationBase
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements


@pytest.mark.parametrize("prepared", ["missing", "tables-only", "complete"])
def test_conversation_verification_never_writes(
    db_uri: str, tmp_path: Path, prepared: str
) -> None:
    uri = f"sqlite:///{tmp_path / 'conversation.db'}"
    engine = utils._create_engine(uri)
    try:
        if prepared != "missing":
            ConversationBase.metadata.create_all(engine)
        if prepared == "complete":
            utils.ensure_fts_table(engine)
        before = sa.inspect(engine).get_table_names()
        with recorded_statements(engines=[sa.Engine]) as statements:
            if prepared == "complete":
                SqlAlchemyConversationStore(
                    db_uri, conversation_storage_location=uri, schema_policy="verify"
                )
            else:
                with pytest.raises(
                    RuntimeError, match="This server requires a ready conversation"
                ):
                    SqlAlchemyConversationStore(
                        db_uri, conversation_storage_location=uri, schema_policy="verify"
                    )
        assert statements
        assert not any(
            statement.lstrip()
            .upper()
            .startswith(("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE", "DROP"))
            for statement in statements
        )
        assert sa.inspect(engine).get_table_names() == before
    finally:
        engine.dispose()
