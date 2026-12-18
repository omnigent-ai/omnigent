import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id, workspace_scope
from omnigent.native.session_todos import validate_session_todos
from omnigent.stores.conversation_store import sqlalchemy_store as store_module
from tests._helpers.statements import recorded_statements

TODOS = [{"content": "Verify the example", "status": "in_progress", "activeForm": "Verifying"}]


def test_plan_validation_is_canonical_and_bounded():
    assert validate_session_todos([{**TODOS[0], "unknown": "discard"}]) == TODOS
    # A harness's own task ID is kept, within bounds.
    assert validate_session_todos([{**TODOS[0], "id": "7"}]) == [{**TODOS[0], "id": "7"}]
    assert validate_session_todos([{**TODOS[0], "id": "x" * 129}]) == TODOS
    assert validate_session_todos([{**TODOS[0], "status": []}]) == []
    invalid = (
        TODOS * 101,
        [{**TODOS[0], "content": "x" * 4097}],
        [{**TODOS[0], "content": "字" * 4096, "activeForm": "字" * 4096}] * 11,
    )
    for value in invalid:
        with pytest.raises(ValueError):
            validate_session_todos(value)


def test_sqlite_writers_preserve_policy_and_plan(tmp_path, monkeypatch):
    store = store_module.SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'concurrent.db'}")
    conv = store.create_conversation(title="Concurrent Plan fixture")
    entered = [threading.Event(), threading.Event()]
    release, decode = threading.Event(), store_module._decode_session_state

    def coordinated_decode(value: str | None) -> tuple[dict[str, object], list[dict[str, object]]]:
        state, todos = decode(value)
        writer = int(threading.current_thread().name.rsplit("_", 1)[1])
        entered[writer].set()
        assert writer != 0 or release.wait(10)
        return state, todos

    monkeypatch.setattr(store_module, "_decode_session_state", coordinated_decode)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="writer") as executor:
        policy_write = executor.submit(store.set_session_state, conv.id, {"policy_counter": 1})
        assert entered[0].wait(10)
        plan_write = executor.submit(store.set_session_todos, conv.id, TODOS)
        blocked = not entered[1].wait(0.5)
        release.set()
        assert blocked
        assert policy_write.result(timeout=10) is None and plan_write.result(timeout=10)

    monkeypatch.setattr(store_module, "_decode_session_state", decode)
    reloaded = store.get_conversation(conv.id)
    assert reloaded and reloaded.session_state == {"policy_counter": 1}
    assert reloaded.session_todos == TODOS


def test_legacy_session_state_rows_read_and_upgrade_cleanly(tmp_path):
    """Rows persisted before Plan storage existed keep their policy state."""
    store = store_module.SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'legacy.db'}")
    conv = store.create_conversation(title="Legacy fixture")
    # A pre-upgrade server wrote the policy dict alone, with json.dumps defaults.
    legacy_state = {"policy_counter": 7, "flags": {"beta": True}}
    with store._session("test_seed_legacy_session_state") as session:
        session.execute(
            update(store_module.SqlConversationMetadata)
            .where(store_module.SqlConversationMetadata.id == conv.id)
            .values(session_state=json.dumps(legacy_state))
        )

    loaded = store.get_conversation(conv.id)
    assert loaded and loaded.session_state == legacy_state
    assert loaded.session_todos == []

    # The first new-format Plan write must not disturb legacy policy keys.
    assert store.set_session_todos(conv.id, TODOS)
    upgraded = store.get_conversation(conv.id)
    assert upgraded and upgraded.session_state == legacy_state
    assert upgraded.session_todos == TODOS

    # Clearing the Plan leaves the row policy-only again, as before the upgrade.
    assert store.set_session_todos(conv.id, [])
    cleared = store.get_conversation(conv.id)
    assert cleared and cleared.session_state == legacy_state
    assert cleared.session_todos == []


@pytest.mark.parametrize("writer", ["state", "todos"])
def test_session_state_writes_read_only_the_shared_state(conversation_store, writer):
    snapshot = {"catalog": {"models": [f"example-model-{index}" for index in range(1500)]}}
    conv = conversation_store.create_conversation(
        title="State projection fixture", inference_snapshot=snapshot
    )
    conversation_store.set_session_state(conv.id, {"policy_counter": 7})
    conversation_store.set_session_usage(conv.id, {"total_tokens": 123})
    conversation_store.set_session_todos(conv.id, TODOS)
    replacement = [{**TODOS[0], "content": "Verify the replacement"}]

    with recorded_statements(engines=[conversation_store._engine]) as statements:
        if writer == "state":
            assert conversation_store.set_session_state(conv.id, {"policy_counter": 8}) is None
        else:
            accepted = conversation_store.set_session_todos(conv.id, replacement)
            assert accepted is not None and accepted.previous == TODOS

    reads = [statement for statement in statements if statement.startswith("SELECT ")]
    writes = [statement for statement in statements if statement.startswith("UPDATE ")]
    assert len(reads) == len(writes) == 1
    for column in SqlConversationMetadata.__table__.columns:
        if column.name not in {"workspace_id", "id", "session_state"}:
            assert not re.search(rf"omnigent_conversation_metadata\.{column.name}\b", reads[0])
    if conversation_store._meta_supports_for_update:
        assert "FOR UPDATE" in reads[0]

    loaded = conversation_store.get_conversation(conv.id)
    assert loaded is not None
    assert loaded.session_state == {"policy_counter": 8 if writer == "state" else 7}
    assert loaded.session_todos == (TODOS if writer == "state" else replacement)
    assert loaded.session_usage == {"total_tokens": 123}
    assert loaded.inference_snapshot == snapshot
    assert loaded.updated_at == conv.updated_at

    write = (
        conversation_store.set_session_state
        if writer == "state"
        else conversation_store.set_session_todos
    )
    value = loaded.session_state if writer == "state" else loaded.session_todos
    with recorded_statements(engines=[conversation_store._engine]) as statements:
        unchanged = write(conv.id, value)
    assert len([statement for statement in statements if statement.startswith("SELECT ")]) == 1
    assert not any(statement.startswith("UPDATE ") for statement in statements)
    if writer == "state":
        assert unchanged is None
    else:
        assert unchanged is not None and unchanged.previous == replacement
        assert unchanged.id != accepted.id

    with recorded_statements(engines=[conversation_store._engine]) as statements:
        with workspace_scope(current_workspace_id() + 1):
            assert write(conv.id, value) is None
        assert write("0" * 32, value) is None
    assert len([statement for statement in statements if statement.startswith("SELECT ")]) == 2
    assert not any(statement.startswith("UPDATE ") for statement in statements)
    assert conversation_store.get_conversation(conv.id) == loaded
