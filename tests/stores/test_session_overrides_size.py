"""The shared JSON bound protects every database backend from oversized overrides."""

import json

import pytest

from omnigent.db.db_models import SqlConversation
from omnigent.errors import OmnigentError
from omnigent.stores.conversation_store.overrides import (
    _SESSION_OVERRIDE_KEYS,
    decode_session_overrides,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.mark.parametrize("prefix", ["", "模型", 'a"b\\c'])
def test_encoded_override_limit_preserves_prior_row(
    conversation_store: SqlAlchemyConversationStore, prefix: str
) -> None:
    store = conversation_store
    conv = store.create_conversation(title="original")
    limit = SqlConversation.__table__.c.session_overrides.type.length
    overhead = len(json.dumps({"model_override": prefix}, separators=(",", ":")))
    model = prefix + "a" * (limit - overhead)
    store.update_conversation(conv.id, model_override=model)
    assert store.get_conversation(conv.id).model_override == model
    with pytest.raises(OmnigentError, match="Session overrides exceed"):
        store.update_conversation(conv.id, model_override=model + "a", title="rejected")
    saved = store.get_conversation(conv.id)
    assert saved.model_override == model
    assert saved.title == "original"


@pytest.mark.parametrize("raw", [None, "", "{}"])
def test_decoding_no_stored_overrides_returns_a_new_all_unset_dict(raw: str | None) -> None:
    """Callers read, modify and write the result, so it must never be shared."""
    first = decode_session_overrides(raw)
    assert list(first.items()) == [(key, None) for key in _SESSION_OVERRIDE_KEYS]
    first["model_override"] = "changed"
    assert decode_session_overrides(raw)["model_override"] is None
