"""``GET /v1/sessions/{id}/items`` renders every stored item shape as the entity path does.

The checked-in corpus ``tests/data/session_item_api_golden.json`` holds stored rows of every
item type and each read-time behavior of the data models: defaults, the ``model`` alias,
dropped unknown keys, lax coercions, label cleanup, whitespace stripping, binary redaction
and rejected shapes. Its expected output was recorded from the entity path
(``parse_item_data`` -> ``ConversationItem`` -> ``to_api_dict``). Rows are written as raw
JSON, as older writers left them, so the read sees them before any normalization.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import SqlConversationItem
from omnigent.db.enum_codecs import encode_item_status, encode_item_type
from omnigent.entities import ConversationItem, PagedList
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

pytestmark = pytest.mark.asyncio

_GOLDEN = json.loads(
    (Path(__file__).parents[2] / "data" / "session_item_api_golden.json").read_text()
)
_RENDERABLE = [case for case in _GOLDEN if "api" in case]
_REJECTED = [case for case in _GOLDEN if "error" in case]


def _store_raw_rows(
    store: SqlAlchemyConversationStore, conversation_id: str, cases: list[dict[str, Any]]
) -> None:
    """Write corpus rows with their stored ``data`` text exactly as recorded."""
    with store._conv_session("test_setup") as session:
        for position, case in enumerate(cases):
            index = _GOLDEN.index(case)
            session.add(
                SqlConversationItem(
                    id=f"{index:032x}",
                    conversation_id=conversation_id,
                    response_id="resp_golden",
                    created_at=1700000000 + index,
                    status=encode_item_status(case["status"]),
                    position=position,
                    type=encode_item_type(case["item_type"]),
                    data=case["data"],
                    search_text="",
                    created_by=case["created_by"],
                )
            )


def _rendered(data: list[dict[str, Any]], page: PagedList[Any]) -> bytes:
    """The route's JSON body for *data* with *page*'s cursors."""
    return json.dumps(
        {
            "object": "list",
            "data": data,
            "first_id": page.first_id,
            "last_id": page.last_id,
            "has_more": page.has_more,
        },
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()


def _parsed(body: bytes) -> Any:
    """
    *body* as JSON, keeping every key's position and each number's exact type and value.

    Only number spelling is left out: the route's encoder may write the same float as
    ``1e+300`` or ``1e300``.
    """
    return json.loads(
        body,
        object_pairs_hook=list,
        parse_int=lambda text: ("int", int(text)),
        parse_float=lambda text: ("float", repr(float(text))),
    )


def _entity_path_body(
    store: SqlAlchemyConversationStore, conversation_id: str, **query: Any
) -> bytes:
    page = store.list_items(conversation_id, **query)
    return _rendered([item.to_api_dict() for item in page.data], page)


@asynccontextmanager
async def _client_for(
    store: SqlAlchemyConversationStore, db_uri: str, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """An in-process client for an app serving *store*."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


class _WrappingStore(SqlAlchemyConversationStore):
    """A store whose ``list_items`` post-processes each item, as a deployment's subclass may."""

    def __init__(
        self, db_uri: str, rewrite: Callable[[ConversationItem], ConversationItem]
    ) -> None:
        super().__init__(db_uri)
        self._rewrite = rewrite

    def list_items(
        self, conversation_id: str, *args: Any, **kwargs: Any
    ) -> PagedList[ConversationItem]:
        page = super().list_items(conversation_id, *args, **kwargs)
        page.data = [self._rewrite(item) for item in page.data]
        return page


async def test_items_page_renders_every_stored_shape_like_the_entity_path(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """One page over the whole corpus equals the recorded entity-path output."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    _store_raw_rows(store, conversation.id, _RENDERABLE)
    async with _client_for(store, db_uri, tmp_path) as client:
        response = await client.get(
            f"/v1/sessions/{conversation.id}/items", params={"limit": 1000}
        )
    assert response.status_code == 200
    golden = [case["api"] for case in _RENDERABLE]
    expected = _rendered(
        golden, PagedList(data=golden, first_id=golden[0]["id"], last_id=golden[-1]["id"])
    )
    assert _parsed(response.content) == _parsed(expected)
    assert _parsed(response.content) == _parsed(
        _entity_path_body(store, conversation.id, limit=1000)
    )


@pytest.mark.parametrize(
    "query",
    [
        {"limit": 20, "after": f"{_GOLDEN.index(_RENDERABLE[60]):032x}", "order": "desc"},
        {"limit": 15, "before": f"{_GOLDEN.index(_RENDERABLE[40]):032x}", "type": "message"},
    ],
)
async def test_items_page_windows_match_the_entity_path(
    runtime_init: None, db_uri: str, tmp_path: Path, query: dict[str, Any]
) -> None:
    """The route forwards cursors, order and type filters to the read it uses."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    _store_raw_rows(store, conversation.id, _RENDERABLE)
    async with _client_for(store, db_uri, tmp_path) as client:
        response = await client.get(f"/v1/sessions/{conversation.id}/items", params=query)
    assert response.status_code == 200
    assert _parsed(response.content) == _parsed(_entity_path_body(store, conversation.id, **query))


# The full rejection matrix runs at the store layer (tests/stores/test_list_item_api_dicts.py).
_ROUTE_REJECTED = [
    case for case in _REJECTED if case["name"] in ("message/phase_user", "message/not_json")
]


@pytest.mark.parametrize("case", _ROUTE_REJECTED, ids=[case["name"] for case in _ROUTE_REJECTED])
async def test_items_page_rejects_what_the_entity_path_rejects(
    runtime_init: None, db_uri: str, tmp_path: Path, case: dict[str, Any]
) -> None:
    """A stored row the data model refuses fails the read with the same error."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    _store_raw_rows(store, conversation.id, [case])
    async with _client_for(store, db_uri, tmp_path) as client:
        with pytest.raises(Exception) as raised:
            await client.get(f"/v1/sessions/{conversation.id}/items")
    assert type(raised.value).__name__ == case["error"]


async def test_items_page_keeps_a_wrapping_store_list_items(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """A store subclass that overrides ``list_items`` still serves the page through it."""
    rewrite_count = 0

    def mark(item: ConversationItem) -> ConversationItem:
        nonlocal rewrite_count
        rewrite_count += 1
        return item.model_copy(update={"response_id": "resp_rewritten"})

    store = _WrappingStore(db_uri, mark)
    conversation = store.create_conversation()
    _store_raw_rows(store, conversation.id, _RENDERABLE)
    async with _client_for(store, db_uri, tmp_path) as client:
        response = await client.get(
            f"/v1/sessions/{conversation.id}/items", params={"limit": 1000}
        )
    assert response.status_code == 200
    rewritten = [{**case["api"], "response_id": "resp_rewritten"} for case in _RENDERABLE]
    expected = _rendered(
        rewritten,
        PagedList(data=rewritten, first_id=rewritten[0]["id"], last_id=rewritten[-1]["id"]),
    )
    assert _parsed(response.content) == _parsed(expected)
    assert rewrite_count == len(_RENDERABLE)
