"""Optional attribution evidence stays bounded independently of transcript size."""

import json

import pytest
from sqlalchemy import event, update

from omnigent.db.compression import CompressedText, encode
from omnigent.db.db_models import SqlConversationItem
from omnigent.entities.conversation import FunctionCallOutputData, MessageData, NewConversationItem
from omnigent.stores.conversation_store import sqlalchemy_store
from tests._helpers.statements import recorded_statements


@pytest.mark.parametrize(
    "case",
    [
        "tool",
        "message",
        "aggregate",
        "multibyte",
        "compressed",
        "compressed_large",
        "invalid_frame",
        "growing",
        "custom_codec",
        "custom_decrypt",
    ],
)
def test_input_evidence_limits_bodies_before_decode(db_uri, tmp_path, monkeypatch, case):
    # SQLite permits legacy text and framed bytes in the same opaque column.
    if case in ("compressed", "compressed_large", "invalid_frame", "custom_decrypt"):
        db_uri = f"sqlite:///{tmp_path / 'frames.db'}"
    store = sqlalchemy_store.SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    candidate = store.append(
        conversation.id,
        [
            NewConversationItem(
                type="message",
                response_id="turn",
                data=MessageData(role="user", content=[]),
            )
        ],
    )[0]
    if case == "tool":
        store.append(
            conversation.id,
            [
                NewConversationItem(
                    type="function_call_output",
                    response_id="turn",
                    data=FunctionCallOutputData(call_id="call", output="x" * 8192),
                )
            ],
        )
    else:
        text = "x" * (700 if case in ("aggregate", "growing") else 1100)
        if case == "multibyte":
            text = "é" * 600
        if case == "compressed":
            text = "small output"
        output = MessageData(
            role="assistant", agent="agent", content=[{"type": "output_text", "text": text}]
        ).model_copy(update={"execution_input": False})
        count = 2 if case in ("aggregate", "growing") else 1
        items = store.append(
            conversation.id,
            [
                NewConversationItem(type="message", response_id="turn", data=output)
                for _ in range(count)
            ],
        )
        if case in ("compressed", "compressed_large", "invalid_frame"):
            with store._conv_engine.begin() as connection:
                connection.execute(
                    update(SqlConversationItem)
                    .where(SqlConversationItem.id == items[0].id)
                    .values(
                        data=b"\x00\x01invalid"
                        if case == "invalid_frame"
                        else encode(output.model_dump_json())
                    )
                )
    if case == "custom_codec":

        class CustomStore(sqlalchemy_store.SqlAlchemyConversationStore):
            def _decode_item_data_batch(self, stored):
                pytest.fail("Unbounded custom codec must not run for optional evidence")

        store = CustomStore(db_uri)
    if case == "custom_decrypt":

        def unbounded_decrypt(_payload):
            pytest.fail("Optional evidence must not call an unbounded decryptor")

        monkeypatch.setattr(
            sqlalchemy_store._CONVERSATION_ITEMS.c.data,
            "type",
            CompressedText(decrypt=unbounded_decrypt),
        )
    decoded = []
    original = sqlalchemy_store._to_item

    def observe(row, data):
        decoded.append(len(data.encode("utf-8")))
        return original(row, data)

    monkeypatch.setattr(sqlalchemy_store, "_to_item", observe)
    changed = False

    def grow(connection, cursor, statement, parameters, context, executemany):
        nonlocal changed
        if case == "growing" and "END AS data" in statement and not changed:
            changed = True
            connection.execute(
                update(SqlConversationItem)
                .where(SqlConversationItem.id == items[0].id)
                .values(data=json.dumps({"role": "assistant", "content": [], "extra": "x" * 2000}))
            )

    event.listen(store._conv_engine, "before_cursor_execute", grow)
    # Growing rows start within this budget but may not borrow another row's allowance.
    budget = 2500 if case == "growing" else 1024
    try:
        with recorded_statements(engines=[store._conv_engine]) as statements:
            result = store.get_uninterrupted_input(
                conversation.id, candidate.id, limit=32, max_bytes=budget
            )
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", grow)
    assert (result is not None) == (case in ("tool", "compressed"))
    assert sum(decoded) <= budget
    if case not in ("tool", "compressed"):
        assert not decoded
    if case == "growing":
        assert changed
    reads = [
        sql for sql in statements if sql.startswith("SELECT") and "FROM conversation_items" in sql
    ]
    assert len(reads) <= 2
    if case == "growing":
        assert len(reads) == 2
    if reads:
        assert "CASE WHEN (conversation_items.type =" in reads[0]
        assert (
            "length(CAST(conversation_items.data AS BLOB))"
            if db_uri.startswith("sqlite")
            else "octet_length(conversation_items.data)"
        ) in reads[0]
        assert all("LIMIT" in sql for sql in reads)
    if case in ("custom_codec", "custom_decrypt"):
        assert not reads
