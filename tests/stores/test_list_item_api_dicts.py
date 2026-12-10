"""``list_item_api_dicts`` returns the pages ``list_items`` + ``to_api_dict`` would.

It reads the same rows as :meth:`list_items` and maps the common item types straight to
their API dicts. Pages, cursors, filters, chunked reads and errors must match, and a
subclass that wraps :meth:`list_items` must keep its behavior.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event

from omnigent.db.db_models import SqlConversationItem
from omnigent.db.enum_codecs import encode_item_status, encode_item_type
from omnigent.entities import (
    CompactionData,
    ConversationItem,
    ErrorData,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
    PagedList,
    ReasoningData,
)
from omnigent.entities.conversation import stored_item_api_fields
from omnigent.errors import StaleCursorError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _transcript(turns: int) -> list[NewConversationItem]:
    """A native-shaped transcript, with the occasional item type the model path renders."""
    items: list[NewConversationItem] = []
    for turn in range(turns):
        items.append(
            NewConversationItem(
                type="message",
                response_id=f"resp_{turn}",
                created_by="alice@example.com" if turn % 4 == 0 else None,
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": f"ask {turn}", "meta": None}],
                    is_meta=turn % 9 == 0,
                ),
            )
        )
        items.append(
            NewConversationItem(
                type="reasoning",
                response_id=f"resp_{turn}",
                data=ReasoningData(
                    agent="agent-a", summary=[{"type": "summary_text", "text": "hmm"}]
                ),
            )
        )
        items.append(
            NewConversationItem(
                type="function_call",
                response_id=f"resp_{turn}",
                data=FunctionCallData(
                    agent="agent-a", name="Bash", arguments='{"command": "ls"}', call_id=f"c{turn}"
                ),
            )
        )
        items.append(
            NewConversationItem(
                type="function_call_output",
                response_id=f"resp_{turn}",
                data=FunctionCallOutputData(call_id=f"c{turn}", output=f"out {turn}\n"),
            )
        )
        items.append(
            NewConversationItem(
                type="message",
                response_id=f"resp_{turn}",
                data=MessageData(
                    role="assistant",
                    agent="agent-a",
                    content=[{"type": "output_text", "text": f"done {turn}"}],
                    phase="final_answer" if turn % 2 else None,
                ),
            )
        )
        if turn % 30 == 29:
            items.append(
                NewConversationItem(
                    type="compaction",
                    response_id=f"resp_{turn}",
                    data=CompactionData(summary="s", last_item_id="i", token_count=3),
                )
            )
        if turn % 40 == 13:
            items.append(
                NewConversationItem(
                    type="error",
                    response_id=f"resp_{turn}",
                    data=ErrorData(source="harness", code="interrupted", message="stopped"),
                )
            )
    return items


def _entity_page(
    store: SqlAlchemyConversationStore, conversation_id: str, **query: Any
) -> PagedList[dict[str, Any]]:
    page = store.list_items(conversation_id, **query)
    return PagedList(
        data=[item.to_api_dict() for item in page.data],
        first_id=page.first_id,
        last_id=page.last_id,
        has_more=page.has_more,
    )


def _assert_same_page(
    actual: PagedList[dict[str, Any]] | None, expected: PagedList[dict[str, Any]]
) -> None:
    assert actual is not None
    # Lists of (key, value) pairs also pin each dict's key order.
    assert [list(item.items()) for item in actual.data] == [
        list(item.items()) for item in expected.data
    ]
    assert (actual.first_id, actual.last_id, actual.has_more) == (
        expected.first_id,
        expected.last_id,
        expected.has_more,
    )


@pytest.fixture()
def transcript(
    conversation_store: SqlAlchemyConversationStore,
) -> tuple[str, list[ConversationItem]]:
    conversation = conversation_store.create_conversation()
    items = conversation_store.append(conversation.id, _transcript(90))
    return conversation.id, items


def test_pages_match_list_items(
    conversation_store: SqlAlchemyConversationStore, transcript: tuple[str, list[ConversationItem]]
) -> None:
    """Every window matches ``list_items``, including pages stitched from several reads."""
    conversation_id, items = transcript
    assert len(items) > 450
    queries: list[dict[str, Any]] = [
        {},
        {"limit": 1},
        {"limit": 200},
        {"limit": 201},
        {"limit": 1000},
        {"limit": 437, "order": "desc"},
        {"limit": 250, "after": items[30].id},
        {"limit": 250, "after": items[300].id, "order": "desc"},
        {"limit": 50, "before": items[120].id},
        {"limit": 50, "before": items[120].id, "order": "desc"},
        {"limit": 1000, "after": items[5].id, "before": items[400].id},
        {"limit": 1000, "after": items[-1].id},
        {"limit": 1000, "type": "message"},
        {"limit": 20, "type": "function_call_output", "order": "desc"},
        {"limit": 1000, "type": "compaction"},
        {"limit": 1000, "type": "native_tool"},
    ]
    for query in queries:
        _assert_same_page(
            conversation_store.list_item_api_dicts(conversation_id, **query),
            _entity_page(conversation_store, conversation_id, **query),
        )


def test_empty_conversation_returns_an_empty_page(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conversation = conversation_store.create_conversation()
    page = conversation_store.list_item_api_dicts(conversation.id)
    assert page is not None
    assert (page.data, page.first_id, page.last_id, page.has_more) == ([], None, None, False)


@pytest.mark.parametrize("cursor", ["after", "before"])
def test_missing_cursor_raises_like_list_items(
    conversation_store: SqlAlchemyConversationStore,
    transcript: tuple[str, list[ConversationItem]],
    cursor: str,
) -> None:
    conversation_id, _ = transcript
    missing = "f" * 32
    with pytest.raises(StaleCursorError):
        conversation_store.list_items(conversation_id, **{cursor: missing})
    with pytest.raises(StaleCursorError):
        conversation_store.list_item_api_dicts(conversation_id, **{cursor: missing})


def test_large_page_reads_in_bounded_statements(
    conversation_store: SqlAlchemyConversationStore, transcript: tuple[str, list[ConversationItem]]
) -> None:
    """A 1000-item page is stitched from reads of at most 200 rows, as ``list_items`` is."""
    conversation_id, _ = transcript
    limits: list[int] = []

    def record(conn, clauseelement, multiparams, params, execution_options) -> None:  # type: ignore[no-untyped-def]
        limit_clause = getattr(clauseelement, "_limit_clause", None)
        value = getattr(limit_clause, "value", None)
        if isinstance(value, int) and "conversation_items" in str(clauseelement):
            limits.append(value)

    event.listen(conversation_store._conv_engine, "before_execute", record)
    try:
        conversation_store.list_item_api_dicts(conversation_id, limit=1000)
    finally:
        event.remove(conversation_store._conv_engine, "before_execute", record)
    assert limits and max(limits) <= 200


class _OverridingStore(SqlAlchemyConversationStore):
    """Overrides ``list_items``, as a deployment's subclass may (ids, item rewrites)."""

    def list_items(
        self, conversation_id: str, *args: Any, **kwargs: Any
    ) -> PagedList[ConversationItem]:
        return super().list_items(conversation_id, *args, **kwargs)


def test_declines_when_a_subclass_overrides_list_items(db_uri: str) -> None:
    """A wrapping subclass gets ``None``, so callers read through its ``list_items``."""
    store = _OverridingStore(db_uri)
    conversation = store.create_conversation()
    store.append(conversation.id, _transcript(2))
    assert store.list_item_api_dicts(conversation.id) is None


def test_declines_when_list_items_is_replaced_on_the_class(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrapper set on the class (instrumentation, an injected fault) still sees every read."""
    original = SqlAlchemyConversationStore.list_items

    def wrapped(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> Any:
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_items", wrapped)
    conversation = conversation_store.create_conversation()
    assert conversation_store.list_item_api_dicts(conversation.id) is None


def test_declines_when_list_items_is_replaced_on_the_instance(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = conversation_store.list_items
    monkeypatch.setattr(
        conversation_store, "list_items", lambda *args, **kwargs: original(*args, **kwargs)
    )
    conversation = conversation_store.create_conversation()
    assert conversation_store.list_item_api_dicts(conversation.id) is None
    monkeypatch.undo()
    assert conversation_store.list_item_api_dicts(conversation.id) is not None


class _EncodedDataStore(SqlAlchemyConversationStore):
    """Stores item data base64-encoded through the documented encode/decode hooks."""

    def _encode_item_data(self, data_json: str) -> str:
        return base64.b64encode(data_json.encode()).decode()

    def _decode_item_data_batch(self, stored: list[str]) -> list[str]:
        return [base64.b64decode(value).decode() for value in stored]


def test_maps_data_through_a_subclass_decode_hook(db_uri: str) -> None:
    """A subclass that only changes how data is stored still gets the direct read."""
    store = _EncodedDataStore(db_uri)
    conversation = store.create_conversation()
    store.append(conversation.id, _transcript(5))
    _assert_same_page(
        store.list_item_api_dicts(conversation.id, limit=1000),
        _entity_page(store, conversation.id, limit=1000),
    )


def _assistant_message(block: str) -> str:
    return '{"role":"assistant","content":[' + block + '],"agent":"a"}'


@pytest.mark.parametrize(
    "data",
    [
        _assistant_message('{"type":"output_text","text":"a \\ud800 b"}'),
        _assistant_message('{"type":"output_text","nested":' + "[" * 250 + "]" * 250 + "}"),
    ],
    ids=["lone_surrogate", "nested_250_deep"],
)
def test_data_only_the_stdlib_parser_reads_falls_back_and_matches(
    conversation_store: SqlAlchemyConversationStore, data: str
) -> None:
    """JSON that ``json.loads`` reads but pydantic's parser refuses renders as main does."""
    assert json.loads(data)
    assert stored_item_api_fields("message", data) is None
    conversation = conversation_store.create_conversation()
    with conversation_store._conv_session("test_setup") as session:
        session.add(
            SqlConversationItem(
                id="b" * 32,
                conversation_id=conversation.id,
                response_id="resp_fallback",
                created_at=1700000000,
                status=encode_item_status("completed"),
                position=0,
                type=encode_item_type("message"),
                data=data,
                search_text="",
                created_by=None,
            )
        )
    _assert_same_page(
        conversation_store.list_item_api_dicts(conversation.id),
        _entity_page(conversation_store, conversation.id),
    )


_REJECTED = [
    case
    for case in json.loads(
        (Path(__file__).parents[1] / "data" / "session_item_api_golden.json").read_text()
    )
    if "error" in case
]


@pytest.mark.parametrize("case", _REJECTED, ids=[case["name"] for case in _REJECTED])
def test_rejected_rows_raise_like_list_items(
    conversation_store: SqlAlchemyConversationStore, case: dict[str, Any]
) -> None:
    """A stored row the data model refuses fails both reads with the same exception."""
    conversation = conversation_store.create_conversation()
    with conversation_store._conv_session("test_setup") as session:
        session.add(
            SqlConversationItem(
                id="a" * 32,
                conversation_id=conversation.id,
                response_id="resp_rejected",
                created_at=1700000000,
                status=encode_item_status(case["status"]),
                position=0,
                type=encode_item_type(case["item_type"]),
                data=case["data"],
                search_text="",
                created_by=case["created_by"],
            )
        )
    for read in (conversation_store.list_items, conversation_store.list_item_api_dicts):
        with pytest.raises(Exception) as raised:
            read(conversation.id)
        assert type(raised.value).__name__ == case["error"], read.__name__
